from typing import List, Dict, Any
import uuid


def chunk_text(text_content: List[Dict[str, Any]], chunk_size: int = 1000, overlap: int = 200) -> List[Dict]:
    """
    Simple whitespace chunker with overlap.
    Returns list of {id: str, text: str}
    """
    result: List[Dict[str, Any]] = []

    if not text_content:
        return result

    for item in text_content:
        item_text = item.get("text", "") or ""
        meta = item.get("meta", {})
        if not item_text.strip():
            continue
        words = item_text.split()
        start = 0
        while start < len(words):
            end = start + chunk_size
            chunk_words = words[start:end]
            chunk_text = " ".join(chunk_words).strip()
            if chunk_text:
                result.append({
                    "id": str(uuid.uuid4()),
                    "text": chunk_text,
                    "meta": {**meta, "source_item_id": item.get("id")}
                })
            if end >= len(words):
                break
            start = max(0, end - overlap)
    return result