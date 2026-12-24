"""Upload one file at a time via the visible Markdown editor in Orca."""
import json
import os
import re
import subprocess
import time
from urllib.parse import urlsplit

# Read only the editor state needed to associate a single image with its new URL.
STATE = r"""(() => {
  if (location.origin !== "https://juejin.cn" || !location.pathname.startsWith("/editor/drafts/")) return null
  const cm = document.querySelector('.CodeMirror')?.CodeMirror
  const area = document.querySelector('.cm-editor .cm-content')
  const value = cm?.getValue?.() ?? area?.innerText
  if (typeof value !== 'string') return null
  const image = /!\[[^\]\n]*\]\(<?(https:\/\/[^\s)>]+)>?(?:\s+"[^"]*")?\)/g
  const matches = [...value.matchAll(image)]
  const inputs = [...document.querySelectorAll('input[type=file]')]
  // The two permanent file inputs on Juejin are for covers and article import.
  // Match the editor's own image help icon to its dynamically created picker.
  const help = [...document.querySelectorAll('.bytemd-help-icon')].filter(el =>
    el.parentElement.querySelector('.bytemd-help-title')?.textContent.trim() === '图片')
  const icons = [...document.querySelectorAll('.bytemd-toolbar-left .bytemd-toolbar-icon')]
    .filter(el => help.some(item => item.innerHTML === el.innerHTML) && el.getClientRects().length)
  const candidates = inputs.filter(i => !i.closest('.coverselector_container,.article-importer')
    && !i.disabled && /image\/|\.gif|\.png/i.test(i.accept))
  return {
    ready: !value.trim() && !document.querySelector('input[placeholder*="标题"],textarea[placeholder*="标题"]')?.value,
    toolbar: icons.length === 1 ? icons[0].getAttribute('bytemd-tippy-path') : null,
    extra: !!value.replace(image, "").trim(),
    links: matches.map(m => m[1]),
    index: candidates.length === 1 ? inputs.indexOf(candidates[0]) : -1
  }
})()"""


class Editor:
    def __init__(self, page, button=None):
        self.button = button
        self.page = page
        self.expected = []
        self.draft = None

    def command(self, action, *flags):
        cli = os.environ.get("ORCA_CLI_COMMAND", "orca")
        cmd = [cli, action, "--page", self.page, *flags, "--json"]
        try:
            reply = subprocess.run(cmd, capture_output=True, timeout=60, check=True)
            result = json.loads(reply.stdout)
            if result.get("ok"):
                return result["result"]
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        raise RuntimeError(f"Orca {action} 未成功，请检查登录状态和草稿，不要自动重传")

    def state(self):
        result = self.command("eval", "--expression", STATE)
        url = result["origin"]
        loc = urlsplit(url)
        data = result["result"]
        if isinstance(data, str):
            data = json.loads(data)
        if (loc.scheme != "https" or loc.netloc != "juejin.cn" or not data
                or not re.fullmatch(r"/editor/drafts/(?:new|[0-9]+)/?", loc.path)):
            raise RuntimeError("请在 Orca 中登录掘金，打开独立的空白 Markdown 草稿")
        if self.draft and self.draft != loc.path:
            raise RuntimeError("草稿已切换")
        if not loc.path.rstrip("/").endswith("/new"):
            self.draft = loc.path
        return url, data

    def upload(self, path):
        url, state = self.state()
        if (state.get("extra") or (not self.expected and not state["ready"])
                or sorted(state["links"]) != sorted(self.expected)):
            raise RuntimeError("草稿不是空白或内容有变化，请使用独立空白草稿")
        if "," in str(path):
            raise ValueError("Orca 将逗号视作多文件分隔符，请先调整路径")
        if self.button:
            self.command("upload", "--expect-url", url, "--element", self.button, "--files", str(path))
        else:
            selector = self.image_input(url, state)
            self.command("upload", "--expect-url", url, "--selector", selector, "--files", str(path))
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            time.sleep(0.6)
            _, after = self.state()
            links = after["links"]
            added = set(links).difference(self.expected)
            if len(added) == 1 and sorted(links) == sorted(self.expected + list(added)):
                self.expected = links
                return added.pop()
            if added:
                raise RuntimeError("检测到意外的图片链接变化，请检查草稿")
        raise RuntimeError("等待图片链接超时，请先核对草稿中已上传的图片")

    def image_input(self, url, state):
        toolbar = state.get("toolbar")
        if toolbar and re.fullmatch(r"[0-9]+", toolbar):
            return f'.bytemd-toolbar-left .bytemd-toolbar-icon[bytemd-tippy-path="{toolbar}"]'
        index = state["index"]
        if index < 0:
            raise RuntimeError("无法唯一识别图片上传入口，请检查编辑器，或使用 --urls")
        # Resolve the input again immediately before upload. Never use the MD import picker.
        marker = 'data-hugo-writing-image'
        expr = f"""(() => {{
          const inputs = [...document.querySelectorAll('input[type=file]')]
          const input = inputs[{index}]
          if (!input || !/image\\/|\\.gif|\\.png/i.test(input.accept)) return false
          inputs.forEach(i => i.removeAttribute('{marker}'))
          input.setAttribute('{marker}', 'true')
          return true
        }})()"""
        marked = self.command("eval", "--expect-url", url, "--expression", expr)
        if marked.get("result") not in (True, "true"):
            raise RuntimeError("图片选择器已变化")
        return f"input[{marker}]"

# The draft CDN can serve an animated WebP to a signed-in browser. Validate
# the bytes returned to that browser, without copying session credentials.
DECODE = r"""(async () => {
  const response = await fetch(location.href, {credentials: 'same-origin'})
  const type = response.headers.get('content-type')?.split(';')[0]
  if (!response.ok || !type?.startsWith('image/')) return null
  const decoder = new ImageDecoder({data: await response.arrayBuffer(), type})
  try {
    await decoder.tracks.ready
    const frames = decoder.tracks.selectedTrack.frameCount
    const last = (await decoder.decode({frameIndex: frames - 1})).image
    const size = [last.displayWidth, last.displayHeight]
    const duration = (last.timestamp + last.duration) / 1000
    last.close()
    return {type, frames, size, duration}
  } finally { decoder.close() }
})()"""


def draft_image(url):
    """Inspect a platform-issued draft image in an isolated tab, then close it."""
    loc = urlsplit(url)
    if loc.scheme != "https" or not re.fullmatch(r"p\d+-xtjj-private\.juejin\.cn", loc.netloc):
        raise ValueError("需要掘金草稿图片地址")
    cli = os.environ.get("ORCA_CLI_COMMAND", "orca")
    try:
        created = subprocess.run([cli, "tab", "create", "--url", url, "--json"],
                                 capture_output=True, check=True, timeout=45)
        tab = Editor(json.loads(created.stdout)["result"]["browserPageId"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
        raise RuntimeError("未能打开草稿图片预览") from error
    try:
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            status = tab.command("eval", "--expression",
                                 "document.readyState === 'complete' && document.contentType.startsWith('image/')")
            if status.get("origin") == url and status.get("result") in (True, "true"):
                result = tab.command("eval", "--expect-url", url, "--expression", DECODE)["result"]
                decoded = json.loads(result) if isinstance(result, str) else result
                if decoded:
                    return decoded
                break
            time.sleep(0.5)
        raise ValueError("浏览器无法验证掘金草稿图片，请检查登录和链接有效期")
    finally:
        subprocess.run([cli, "tab", "close", "--page", tab.page, "--json"], capture_output=True, timeout=15)
