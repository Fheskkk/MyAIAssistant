"""scripts/fetch_live2d_assets.py ——下载 Live2D Cubism Core（形象运行库）。

    python scripts/fetch_live2d_assets.py [--dest DIR] [--core-url URL] [--force] [--check]

运维 CLI（不在 pytest 内）：把形象运行库 Cubism Core（live2dcubismcore.min.js）
下载到前端静态目录（默认 frontend/public/live2d/，gitignored——绝不入库）。
构建前端时它随 public/ 进入 frontend/dist/，打进桌面客户端安装包并由客户端从
本机包内加载（后端不托管该文件）；GitHub 的 PC 打包流程会在构建前自动下载。
缺少它时形象功能降级为不可用，不影响其余功能。
形象模型不走本脚本：模型放在 <数据根>/avatars/<形象 id>/（在设置页导入 ZIP，
或手动放入该目录）。

合规前提：
- Cubism Core 是 Live2D Inc. 专有二进制，《Live2D Cubism SDK Release License》
  不许可在公开仓库再分发——本脚本代为取用，使用者须自行同意该许可；
- 运行本脚本即视为使用者已自行审阅并同意上述许可；本脚本不改写许可文本，
  也不二次分发资产（只做点对点下载到本机 gitignored 目录）。

行为：
- 下载 live2dcubismcore.min.js 到 <dest>/live2dcubismcore.min.js；
- 幂等：目标文件已存在且非 --force → 跳过；--check 只核在场性，不联网；
- 下载失败 → 报错 exit 1。
"""

from __future__ import annotations

import argparse
import sys
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1] # 仓库根
DEFAULT_DEST = REPO_ROOT / "frontend" / "public" / "live2d"
DEFAULT_CORE_URL = "https://cubism.live2d.com/sdk-web/cubismcore/live2dcubismcore.min.js"

USER_AGENT = "MyAIAssistant-fetch-live2d-assets/1.0 (ops; user-agreed Live2D license)"


def _download(url: str, target: Path, force: bool) -> str:
    """单文件下载（幂等：已存在且非 force → skip）。返回 'downloaded' | 'skipped'。"""
    if target.is_file() and not force:
        print(f"  skip  {target}（已存在，--force 覆盖）")
        return "skipped"
    target.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 ——固定官方源，CLI 显式传参可覆盖
        payload = response.read()
    target.write_bytes(payload)
    print(f"  get   {target}  <-  {url}  ({len(payload)} bytes)")
    return "downloaded"


def main(argv: list[str] | None = None) -> int:
    # Windows CI/重定向输出可能是 cp1252 等编码，中文提示不能因此崩溃。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="下载 Live2D Cubism Core（资产不入库）")
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST, help=f"下载目标目录（默认 {DEFAULT_DEST}，gitignored）")
    parser.add_argument("--core-url", default=DEFAULT_CORE_URL, help="Cubism Core 官方分发 URL")
    parser.add_argument("--force", action="store_true", help="已存在也重新下载")
    parser.add_argument("--check", action="store_true", help="只核在场性（零网络零下载）")
    args = parser.parse_args(argv)

    core_target: Path = args.dest / "live2dcubismcore.min.js"

    print("== 下载 Live2D Cubism Core（资产不入库——专有二进制，")
    print("   使用者须已自行同意《Live2D Cubism SDK Release License》） ==")

    if args.check:
        if not core_target.is_file():
            print(f"CHECK: 缺失 {core_target}（形象功能将降级为不可用）")
            return 1
        print(f"CHECK: 在场 {core_target}")
        return 0

    try:
        _download(args.core_url, core_target, args.force)
    except Exception as exc:  # noqa: BLE001 ——运维 CLI：下载失败带原因报错即止
        print(f"FAIL: {exc}\n（缺少 Core 时形象功能降级为不可用，不影响其余功能；", file=sys.stderr)
        print("亦可手动从 Live2D 官方页下载后放到上述路径）", file=sys.stderr)
        return 1

    print(f"DONE：Cubism Core 已落位 {core_target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
