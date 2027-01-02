"""本地稿件列表和全文。"""

import fnmatch
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException

from core import paths

router = APIRouter()
OUTPUT_DIR = Path(paths.data("output"))


@router.get("/api/stories", response_model=dict)
def api_stories():
    """output/ 故事列表（倒序，最新在前）。"""
    stories = []
    try:
        with os.scandir(OUTPUT_DIR) as entries:
            for entry in entries:
                if not fnmatch.fnmatch(entry.name, "story_*.md") or not entry.is_file():
                    continue
                try:
                    stat = entry.stat()
                except FileNotFoundError:
                    continue
                stories.append({"name": entry.name, "size": stat.st_size,
                                "mtime": stat.st_mtime})
    except FileNotFoundError:
        return {"stories": []}
    stories.sort(key=lambda item: item["mtime"], reverse=True)
    return {"stories": stories}


@router.get("/api/story")
def api_story(name: str):
    """单个故事全文；只用 basename，防路径穿越。"""
    if not name or name != Path(name).name:
        raise HTTPException(400, "非法文件名")
    path = OUTPUT_DIR / name
    if not path.is_file():
        raise HTTPException(404, "故事不存在")
    text = path.read_text(encoding="utf-8", errors="replace")
    return {"name": name, "text": text}
