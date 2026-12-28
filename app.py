import os
import io
import re
import zipfile
import base64
import logging
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

import requests
from flask import Flask, request, jsonify

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

WORKER_SHARED_SECRET = os.environ.get("WORKER_SHARED_SECRET", "")
GOOGLE_CLOUD_VISION_API_KEY = os.environ.get("GOOGLE_CLOUD_VISION_API_KEY", "")
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(40 * 1024 * 1024)))
MAX_UNCOMPRESSED_BYTES = int(os.environ.get("MAX_UNCOMPRESSED_BYTES", str(150 * 1024 * 1024)))
MAX_IMAGE_BYTES = int(os.environ.get("MAX_IMAGE_BYTES", str(20 * 1024 * 1024)))
VISION_TIMEOUT = int(os.environ.get("VISION_TIMEOUT", "60"))

app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES

NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "v": "urn:schemas-microsoft-com:vml",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}

def local_name(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag

def xml_text(element):
    parts = []
    for node in element.iter():
        name = local_name(node.tag)
        if name == "t" and node.text:
            parts.append(node.text)
        elif name == "tab":
            parts.append("\t")
        elif name in ("br", "cr"):
            parts.append("\n")
    return "".join(parts)

def relationships(zf, rels_path):
    try:
        root = ET.fromstring(zf.read(rels_path))
    except Exception:
        return {}
    result = {}
    for rel in root.findall("rel:Relationship", NS):
        rid = rel.attrib.get("Id")
        target = rel.attrib.get("Target", "")
        mode = rel.attrib.get("TargetMode", "")
        if rid and target:
            result[rid] = (target, mode)
    return result

def resolve_target(source_part, target):
    if target.startswith("/"):
        return target.lstrip("/")
    parent = source_part.rsplit("/", 1)[0] if "/" in source_part else ""
    path = os.path.normpath(os.path.join(parent, target)).replace("\\", "/")
    return path.lstrip("./")

def vision_ocr(image_bytes):
    if not GOOGLE_CLOUD_VISION_API_KEY:
        raise RuntimeError("GOOGLE_CLOUD_VISION_API_KEY is not configured")
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise RuntimeError("image exceeds MAX_IMAGE_BYTES")
    endpoint = "https://vision.googleapis.com/v1/images:annotate"
    payload = {
        "requests": [{
            "image": {"content": base64.b64encode(image_bytes).decode("ascii")},
            "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
            "imageContext": {"languageHints": ["my", "en"]}
        }]
    }
    response = requests.post(
        endpoint, params={"key": GOOGLE_CLOUD_VISION_API_KEY},
        json=payload, timeout=VISION_TIMEOUT
    )
    response.raise_for_status()
    data = response.json()
    item = data.get("responses", [{}])[0]
    if item.get("error"):
        raise RuntimeError(item["error"].get("message", "Vision API error"))
    annotation = item.get("fullTextAnnotation") or {}
    return annotation.get("text", "")

def extract_docx(data, file_id, file_name):
    warnings = []
    output = []
    images_seen = set()
    total_uncompressed = 0

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        infos = zf.infolist()
        for info in infos:
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
                raise ValueError("DOCX uncompressed content exceeds configured limit")
        names = set(zf.namelist())

        main_part = "word/document.xml"
        if main_part not in names:
            raise ValueError("The uploaded file is not a valid DOCX document")

        rel_map = relationships(zf, "word/_rels/document.xml.rels")
        image_to_rid = {}
        for rid, (target, mode) in rel_map.items():
            if mode.lower() == "external":
                continue
            resolved = resolve_target(main_part, target)
            if resolved.startswith("word/media/") or "/media/" in resolved:
                image_to_rid[rid] = resolved

        # Extract paragraphs and OCR images in the order they occur in document.xml.
        root = ET.fromstring(zf.read(main_part))
        body = root.find(".//w:body", NS)
        if body is not None:
            for child in list(body):
                tag = local_name(child.tag)
                if tag == "p":
                    para_parts = []
                    for node in child.iter():
                        ntag = local_name(node.tag)
                        if ntag == "t" and node.text:
                            para_parts.append(node.text)
                        elif ntag == "tab":
                            para_parts.append("\t")
                        elif ntag in ("br", "cr"):
                            para_parts.append("\n")
                        elif ntag == "blip":
                            rid = node.attrib.get("{%s}embed" % NS["r"]) or node.attrib.get("{%s}link" % NS["r"])
                            media_path = image_to_rid.get(rid)
                            if media_path and media_path not in images_seen:
                                images_seen.add(media_path)
                                try:
                                    ocr = vision_ocr(zf.read(media_path))
                                    if ocr.strip():
                                        para_parts.append("\n[IMAGE OCR]\n" + ocr.strip() + "\n")
                                except Exception as exc:
                                    warnings.append({
                                        "media": media_path,
                                        "reason": str(exc)
                                    })
                                    para_parts.append(
                                        "\n[OCR_FAILED: file_id=%s, media=%s, reason=%s]\n"
                                        % (file_id, media_path, str(exc))
                                    )
                        elif ntag == "imagedata":
                            rid = node.attrib.get("{%s}id" % NS["r"])
                            media_path = image_to_rid.get(rid)
                            if media_path and media_path not in images_seen:
                                images_seen.add(media_path)
                                try:
                                    ocr = vision_ocr(zf.read(media_path))
                                    if ocr.strip():
                                        para_parts.append("\n[IMAGE OCR]\n" + ocr.strip() + "\n")
                                except Exception as exc:
                                    warnings.append({"media": media_path, "reason": str(exc)})
                                    para_parts.append("[OCR_FAILED: file_id=%s, media=%s, reason=%s]" % (file_id, media_path, str(exc)))
                    paragraph = "".join(para_parts).strip()
                    if paragraph:
                        output.append(paragraph)
                elif tag == "tbl":
                    for row in child.findall(".//w:tr", NS):
                        cells = []
                        for cell in row.findall("./w:tc", NS):
                            cells.append(xml_text(cell).strip().replace("\n", " "))
                        if any(cells):
                            output.append(" | ".join(cells))

        # Include headers, footers, footnotes, and endnotes after main body.
        supplemental = [
            n for n in names
            if re.fullmatch(r"word/(header|footer)\d+\.xml", n)
            or n in ("word/footnotes.xml", "word/endnotes.xml")
        ]
        for part in sorted(supplemental):
            try:
                part_root = ET.fromstring(zf.read(part))
                txt = xml_text(part_root).strip()
                if txt:
                    output.append("\n[" + part.split("/")[-1] + "]\n" + txt)
            except Exception as exc:
                warnings.append({"media": part, "reason": "XML parse failed: " + str(exc)})

        # Also OCR any linked media not already encountered in the document body.
        for rid, media_path in image_to_rid.items():
            if media_path in images_seen or media_path not in names:
                continue
            images_seen.add(media_path)
            try:
                ocr = vision_ocr(zf.read(media_path))
                if ocr.strip():
                    output.append("\n[IMAGE OCR: %s]\n%s" % (media_path, ocr.strip()))
            except Exception as exc:
                warnings.append({"media": media_path, "reason": str(exc)})
                output.append("[OCR_FAILED: file_id=%s, media=%s, reason=%s]" % (file_id, media_path, str(exc)))

    return {
        "file_id": file_id,
        "file_name": file_name,
        "status": "success" if not warnings else "success_with_warnings",
        "text_content": "\n\n".join(output).strip(),
        "ocr_warnings_count": len(warnings),
        "extracted_images_count": len(images_seen),
        "warnings": warnings,
        "processed_at": datetime.now(timezone.utc).isoformat()
    }

@app.get("/health")
def health():
    return jsonify({"status": "ok"})

@app.post("/extract-docx")
def extract_endpoint():
    if not WORKER_SHARED_SECRET:
        return jsonify({"error": "Worker secret is not configured"}), 500
    supplied = request.headers.get("X-Worker-Token", "")
    if supplied != WORKER_SHARED_SECRET:
        return jsonify({"error": "Unauthorized"}), 401

    uploaded = request.files.get("file")
    if uploaded is None:
        return jsonify({"error": "Upload a DOCX in multipart field named 'file'"}), 400
    data = uploaded.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        return jsonify({"error": "File exceeds upload size limit"}), 413

    file_id = request.form.get("file_id", "")
    file_name = request.form.get("file_name") or uploaded.filename or "document.docx"
    try:
        result = extract_docx(data, file_id, file_name)
        return jsonify(result)
    except zipfile.BadZipFile:
        return jsonify({"error": "Invalid DOCX ZIP container"}), 400
    except Exception as exc:
        app.logger.exception("DOCX extraction failed")
        return jsonify({"error": str(exc), "file_id": file_id, "file_name": file_name}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
