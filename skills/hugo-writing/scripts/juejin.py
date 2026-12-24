# /// script
# requires-python = ">=3.10"
# dependencies = ["pillow>=11.3", "tree-sitter>=0.25,<0.28", "tree-sitter-markdown>=0.5,<0.6"]
# ///
"""Inspect Markdown locally, or export a verified Juejin copy without rewriting prose."""
import argparse
import hashlib
import html
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
from datetime import datetime
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from PIL import Image
from tree_sitter import Language, Parser
import tree_sitter_markdown as grammar

from juejin_editor import Editor, draft_image

MAX_MD = 10 * 1024 * 1024
PORTRAIT_WIDTH = 300
# Only accept the remote image markup that this exporter emits.
PORTRAIT_TAG = re.compile(
    rb'<img src="(https://[^"<>]+)" alt="[^"<>]*"(?: title="[^"<>]*")? width="[1-9][0-9]*">'
)


def walk(node):
    pending = [node]
    while pending:
        current = pending.pop()
        yield current
        pending.extend(reversed(current.named_children))


def key(label):
    return " ".join(label.decode().casefold().split())


def destinations(source, figures=None):
    """Keep original byte ranges, even for nested images, CRLF and CJK prose."""
    root = Parser(Language(grammar.language())).parse(source).root_node
    inline = Parser(Language(grammar.inline_language()))
    definitions = {}
    for node in walk(root):
        if node.type == "link_reference_definition":
            label, dest = node.named_children[:2]
            definitions.setdefault(key(label.text[1:-1]), dest)
    ranges = set()
    for block in walk(root):
        if block.type not in ("inline", "pipe_table_cell", "html_block"):
            continue
        for node in walk(inline.parse(block.text).root_node):
            if node.type == "html_tag" and (tag := PORTRAIT_TAG.fullmatch(node.text)):
                offset = block.start_byte + node.start_byte
                ranges.add((offset + tag.start(1), offset + tag.end(1)))
                continue
            if node.type in ("html_tag", "html_block") and re.match(rb"<(?:img|picture|source)\b", node.text, re.I):
                raise ValueError("请先把 HTML 图片改为 Markdown 图片语法")
            if node.type != "image":
                continue
            parts = {child.type: child for child in node.named_children}
            dest = parts.get("link_destination")
            base = block.start_byte
            if dest is None:
                label = parts.get("link_label")
                desc = parts.get("image_description")
                ref = label.text[1:-1] if label else (desc.text if desc else b"")
                dest = definitions.get(key(ref))
                if not dest or block.text[node.end_byte:].startswith(b"("):
                    raise ValueError(f"第 {block.start_point.row + node.start_point.row + 1} 行图片地址无效，请检查空格、括号或引用")
                base = 0
            span = (base + dest.start_byte, base + dest.end_byte)
            ranges.add(span)
            if (figures is not None and block.type == "inline" and block.parent.type == "paragraph"
                    and block.parent.parent.type == "section" and node.text == block.text.strip()):
                desc = parts.get("image_description")
                title = next((c for c in dest.parent.named_children if c.type == "link_title"), None)
                figures.setdefault(span, []).append((
                    block.start_byte + node.start_byte, block.start_byte + node.end_byte,
                    desc.text.decode() if desc else "", title.text[1:-1].decode() if title else "",
                ))
    for start, end in sorted(ranges):
        value = source[start:end].decode()
        if value.startswith("<") and value.endswith(">"):
            value = value[1:-1]
        yield start, end, html.unescape(re.sub(r"\\([()\\])", r"\1", value))


def image_info(data):
    with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "GIF", "WEBP"]) as img:
        frames = getattr(img, "n_frames", 1)
        for index in range(frames):
            img.seek(index)
            img.load()
        return img.format, frames, img.size


def inspect(source, folder):
    source.decode("utf-8")
    if len(source) > MAX_MD:
        raise ValueError("Markdown 超过 10 MB")
    assets, remote = {}, set()
    for start, end, value in destinations(source):
        url = urlsplit(value)
        if url.scheme == "https":
            validate_url(value)
            remote.add(value)
            continue
        if url.scheme or url.netloc or url.query or url.fragment:
            raise ValueError("图片需使用相对路径或公开 HTTPS 直链")
        rel = Path(unquote(url.path))
        path = (folder / rel).resolve()
        if rel.is_absolute() or not path.is_relative_to(folder):
            raise ValueError("图片超出文章目录，请先将素材放在文章目录下")
        if not path.is_file():
            raise ValueError(f"缺少图片 {rel}")
        if path not in assets:
            data = path.read_bytes()
            try:
                info = image_info(data)
            except Exception as error:
                raise ValueError(f"无法完整解码 {rel}，请检查图片格式和文件内容") from error
            assets[path] = (hashlib.sha256(data).hexdigest(), info, [])
        assets[path][2].append((start, end))
    return assets, remote


def validate_url(value):
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.port not in (443, None) or re.search(r'[\s<>\\\x00-\x1f]', value)):
        raise ValueError("需要不含登录信息的 HTTPS 图片直链")
    return url.hostname


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("图片发生重定向，请提供最终直链")


def download(value):
    host = validate_url(value)
    try:
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
            raise ValueError("图片地址需指向公网")
        req = Request(value, headers={"Accept": "image/*"})
        with build_opener(NoRedirect()).open(req, timeout=20) as response:
            if response.status != 200 or not response.headers.get_content_type().startswith("image/"):
                raise ValueError("响应不是图片")
            data = response.read()
        return image_info(data)
    except Exception as error:
        raise ValueError(f"{host} 图片无法公开读取或解码，请检查防盗链、有效期及原图格式") from error


def check_draft_image(path, url):
    expires = parse_qs(urlsplit(url).query).get("x-orig-expires", [None])[0]
    if expires:
        expiry = datetime.fromtimestamp(int(expires)).astimezone()
        if expiry.timestamp() <= datetime.now().timestamp():
            raise ValueError("掘金草稿图片签名已过期")
        print(f"掘金草稿临时链接，签名到期 {expiry.isoformat()}，仅验证当前浏览器内的显示")
    decoded = draft_image(url)
    with Image.open(path) as image:
        if tuple(decoded["size"]) != image.size:
            raise ValueError(f"{path.name} 在掘金显示的尺寸不同")
        if image.format == "GIF" and image.n_frames > 1:
            duration = 0
            for index in range(image.n_frames):
                image.seek(index)
                duration += image.info.get("duration", 0)
            if decoded["frames"] < 2 or abs(decoded["duration"] - duration) > 100:
                raise ValueError(f"{path.name} 动画丢失或总时长改变")
            print(f"动画总时长 {duration} ms，原始 {image.n_frames} 帧")
    return decoded["type"].split("/")[-1].upper(), decoded["frames"]


def format_portraits(source, images):
    """Center standalone portrait animations without resampling the source."""
    figures, edits = {}, []
    for a, b, url in destinations(source, figures):
        if not figures.get((a, b)):
            continue
        _, frames, (width, height) = images[url]
        if frames < 2 or width >= height:
            continue
        for start, end, alt, title in figures[a, b]:
            title_attr = f' title="{html.escape(html.unescape(title))}"' if title else ""
            tag = (f'<p align="center"><img src="{html.escape(url)}" '
                   f'alt="{html.escape(html.unescape(alt))}"{title_attr} '
                   f'width="{min(width, PORTRAIT_WIDTH)}"></p>')
            edits.append((start, end, tag.encode()))
    for start, end, tag in sorted(edits, reverse=True):
        source = source[:start] + tag + source[end:]
    return source


def export(source, folder, assets, remote, upload, fetch=download, *, editor_links=False):
    images = {url: fetch(url) for url in sorted(remote)}
    uploaded, changes = {}, []
    for path, (digest, info, ranges) in assets.items():
        rel = path.relative_to(folder)
        if digest not in uploaded:
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError(f"图片在预检后变化，请重新检查 {rel}")
            url = upload(path)
            validate_url(url)
            if url in uploaded.values():
                raise ValueError(f"不同图片收到相同链接，已停止处理 {rel}")
            if editor_links and re.fullmatch(r"p\d+-xtjj-private\.juejin\.cn", urlsplit(url).netloc):
                actual = check_draft_image(path, url)
            else:
                actual = fetch(url)
                if info[0] == "GIF" and actual[:2] != info[:2]:
                    raise ValueError(f"{rel} 在上传后格式或帧数改变，原图 {info}，远端 {actual}")
            images[url] = info
            uploaded[digest] = url
            print(f"已验证 {rel} · {actual[0]} · {actual[1]} 帧")
        url = uploaded[digest]
        changes.extend((a, b, url.encode()) for a, b in ranges)
    for a, b, value in sorted(changes, reverse=True):
        source = source[:a] + value + source[b:]
    source = format_portraits(source, images)
    remaining, found = inspect(source, folder)
    if remaining or found != remote.union(uploaded.values()):
        raise ValueError("链接替换结果不完整，未生成发布版")
    return source


def write_new(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "article.md"
        staged.write_bytes(data)
        os.link(staged, path)


def run():
    parser = argparse.ArgumentParser(description="默认仅本地预检。指定 --page 时通过掘金空白草稿上传图片，--urls 复用已有直链。")
    parser.add_argument("article", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--page", help="Orca 掘金空白编辑器的 browserPageId")
    mode.add_argument("--urls", type=Path, help="相对路径到 HTTPS 直链的本地 JSON 对照表")
    mode.add_argument("--verify-only", action="store_true", help="校验纯远程图片稿并导出")
    parser.add_argument("--image-button", help="已核实的 Orca 插入图片按钮引用，例如 @e6")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.image_button and (not args.page or not re.fullmatch(r"@e[0-9]+", args.image_button)):
        parser.error("--image-button 仅与 --page 一起使用，需要图片按钮引用")
    article = args.article.resolve(strict=True)
    if article.suffix.lower() != ".md":
        parser.error("需要 .md 文件")
    source = article.read_bytes()
    folder = article.parent
    assets, remote = inspect(source, folder)
    print(f"本地 {len(assets)} 个文件，去重后 {len({v[0] for v in assets.values()})} 个，已有远程链接 {len(remote)} 个")
    for path, (_, info, ranges) in assets.items():
        print(f"{path.relative_to(folder)} · {info[0]} · {info[1]} 帧 · {len(ranges)} 处")
    if not (args.page or args.urls or args.verify_only):
        print("仅本地预检，未上传或写出文件")
        return
    output = args.output or article.with_name(article.stem + "-掘金发布版.md")
    if output.suffix.lower() != ".md" or output.exists() or output.is_symlink() or not output.parent.is_dir():
        parser.error("请指定现有目录下未占用的新 .md 路径")
    if args.verify_only and assets:
        parser.error("仍有本地图片")
    if args.urls:
        mapping = json.loads(args.urls.read_text(encoding="utf-8"))
        def upload(path):
            url = mapping.get(path.relative_to(folder).as_posix())
            if not isinstance(url, str):
                raise ValueError(f"缺少直链 {path.name}")
            return url
    else:
        upload = Editor(args.page, args.image_button).upload if args.page else None
    result = export(source, folder, assets, remote, upload, editor_links=bool(args.page))
    write_new(output, result)
    print(f"已生成 {output}，共 {len(result)} 字节。未发布文章。")


if __name__ == "__main__":
    try:
        run()
    except (ValueError, OSError, RuntimeError) as error:
        sys.exit(f"停止导出。{error}")
