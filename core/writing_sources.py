"""运行时、历史版本和打包工具采用相同的写作源码指纹。"""

import hashlib
from pathlib import Path

# V7 及更早版本的清单也是历史证据。新增来源只用于 V8 及后续标签。
_V8_SOURCES = frozenset({
    "core/writing_choice.py", "core/writing_strategies.py", "core/reference_corpus.py",
    "core/story_text.py", "core/detectors.py", "core/originality.py", "core/zhihu_links.py",
    "core/topic_evidence.py", "workflows/topic_material.py",
})
OPTIONAL_WRITING_FILES = _V8_SOURCES | {
    "core/reference_sample.py", "core/story_editor.py", "core/story_length.py",
    "core/recent_names.py", "core/writing_sources.py", "core/story_studio.py",
    "core/topic_radar.py", "core/topic_selector.py", "core/zhihu_format.py",
}
WRITING_FILES = OPTIONAL_WRITING_FILES | {
    "story_prompt.py", "story_generation.py", "story_scoring.py", "config/story.py",
    "applications/zhihu_story/prompts.py", "workflows/workflow_generation.py",
}
LEGACY_WRITING_FILES = WRITING_FILES - _V8_SOURCES


def writing_fingerprint(read, *, files=WRITING_FILES, packaged=False):
    """read(path) 对不存在的源码返回 None。安装包没有明文源码时使用随包历史。"""
    digest = hashlib.sha256()
    found = False
    for name in sorted(files):
        data = read(name)
        if data is None:
            if name in OPTIONAL_WRITING_FILES:
                continue
            data = b"<missing>"
        else:
            found = True
        digest.update(name.encode() + b"\0" + data.replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest() if found or not packaged else None


def directory_fingerprint(root, **options):
    def read(name):
        path = Path(root) / name
        return path.read_bytes() if path.is_file() else None

    return writing_fingerprint(read, **options)
