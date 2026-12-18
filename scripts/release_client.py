#!/usr/bin/env python3
"""准备三端版本号、正式发布 tag 与代码 tag；安装包构建和 Release 均由 GitHub Actions 完成。

版本规则（三段式 X.Y.Z，三端独立）：
  - 后端：src/version.py
  - PC：frontend/src-tauri/tauri.conf.json（同步 package.json / package-lock.json / Cargo.toml / Cargo.lock）
  - 安卓：mobile/android/app/build.gradle（同步 package.json / package-lock.json；versionCode = X*10000 + Y*100 + Z）

Tag 规则：
  - 正式发布中性 tag：release-YYYY.MM.DD（同日多次追加 -2、-3…），推送后自动触发 release.yml 构建两端并发布 Latest
  - 分端代码 tag：server-vX.Y.Z / pc-vX.Y.Z / android-vX.Y.Z，仅作代码标记，不触发 Release

用法示例：
  python scripts/release_client.py --pc patch --dry-run
  python scripts/release_client.py --pc 0.10.0 --android 0.10.0 --server 0.10.0 --push
  python scripts/release_client.py --android minor --notes "新增记账导出" --push

CI 校验：
  python scripts/release_client.py --check-versions --json
  python scripts/release_client.py --validate-tag release-2026.12.16 --json
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_VERSION_FILE = REPO_ROOT / "src" / "version.py"
FRONTEND = REPO_ROOT / "frontend"
TAURI_CONF = FRONTEND / "src-tauri" / "tauri.conf.json"
PACKAGE_JSON = FRONTEND / "package.json"
PACKAGE_LOCK = FRONTEND / "package-lock.json"
CARGO_TOML = FRONTEND / "src-tauri" / "Cargo.toml"
CARGO_LOCK = FRONTEND / "src-tauri" / "Cargo.lock"
MOBILE_PACKAGE = REPO_ROOT / "mobile" / "package.json"
MOBILE_PACKAGE_LOCK = REPO_ROOT / "mobile" / "package-lock.json"
ANDROID_GRADLE = REPO_ROOT / "mobile" / "android" / "app" / "build.gradle"

CN_TZ = timezone(timedelta(hours=8))
SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
RELEASE_TAG_RE = re.compile(
    r"^release-(?P<year>[1-9]\d{3})\.(?P<month>0[1-9]|1[0-2])\.(?P<day>0[1-9]|[12]\d|3[01])"
    r"(?:-(?P<seq>[2-9]\d*))?$"
)


@dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"

    def bump(self, part: str) -> "SemVer":
        if part == "major":
            return SemVer(self.major + 1, 0, 0)
        if part == "minor":
            return SemVer(self.major, self.minor + 1, 0)
        if part == "patch":
            return SemVer(self.major, self.minor, self.patch + 1)
        raise ValueError(f"未知升级段：{part!r}")

    def android_version_code(self) -> int:
        if self.minor >= 100 or self.patch >= 100:
            raise ValueError(f"安卓版本号 Y/Z 段须小于 100：{self}")
        return self.major * 10000 + self.minor * 100 + self.patch


def parse_semver(value: str) -> SemVer:
    text = value.strip()
    match = SEMVER_RE.fullmatch(text)
    if not match:
        raise ValueError(f"非法三段式版本号：{value!r}（应为 X.Y.Z，无前导零）")
    return SemVer(int(match.group(1)), int(match.group(2)), int(match.group(3)))


def resolve_version(current: SemVer, spec: str | None) -> SemVer:
    if spec is None:
        return current
    cleaned = spec.strip()
    if cleaned in {"major", "minor", "patch"}:
        return current.bump(cleaned)
    return parse_semver(cleaned)


def compute_release_tag(tags: list[str], now: datetime | None = None) -> str:
    """计算当天中性正式发布 tag：release-YYYY.MM.DD，同日多次追加 -2、-3…"""
    now = now or datetime.now(CN_TZ)
    base = f"release-{now.year:04d}.{now.month:02d}.{now.day:02d}"
    existing = {tag.strip() for tag in tags}
    if base not in existing:
        return base
    seq = 2
    while f"{base}-{seq}" in existing:
        seq += 1
    return f"{base}-{seq}"


def validate_release_tag_format(tag: str) -> None:
    if not RELEASE_TAG_RE.fullmatch(tag.strip()):
        raise ValueError(
            f"非法正式发布 tag：{tag!r}；应为 release-YYYY.MM.DD 或 release-YYYY.MM.DD-N"
        )


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        detail = (proc.stdout or "") + (proc.stderr or "")
        raise SystemExit(f"命令失败：{' '.join(cmd)}\n{detail}")
    return proc


def git(*args: str, check: bool = True) -> str:
    return run(["git", *args], check=check).stdout


def push_with_retry(*refs: str, attempts: int = 3) -> None:
    for attempt in range(1, attempts + 1):
        proc = run(["git", "push", "origin", *refs], check=False)
        if proc.returncode == 0:
            print(f"→ 已推送：{' '.join(refs)}")
            return
        if attempt < attempts:
            time.sleep(3)
    detail = (proc.stderr or proc.stdout or "未知错误").strip()
    raise SystemExit(f"推送重试 {attempts} 次仍失败：{detail}")


def read_server_version() -> str:
    text = SERVER_VERSION_FILE.read_text(encoding="utf-8")
    match = re.search(r'^SERVER_VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match:
        raise ValueError(f"无法解析 {SERVER_VERSION_FILE} 中的 SERVER_VERSION")
    return match.group(1)


def write_server_version(version: str) -> bool:
    text = SERVER_VERSION_FILE.read_text(encoding="utf-8")
    updated, count = re.subn(
        r'^(SERVER_VERSION\s*=\s*")[^"]+(")',
        rf'\g<1>{version}\g<2>',
        text,
        count=1,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise ValueError(f"无法更新 {SERVER_VERSION_FILE} 中的 SERVER_VERSION")
    if updated == text:
        return False
    SERVER_VERSION_FILE.write_text(updated, encoding="utf-8")
    return True


def read_android_version(text: str | None = None) -> str:
    content = text if text is not None else ANDROID_GRADLE.read_text(encoding="utf-8")
    match = re.search(r'^\s*def\s+appVersionName\s*=\s*"([^"]+)"', content, re.MULTILINE)
    if not match:
        raise ValueError("无法在 build.gradle 中解析 def appVersionName")
    return match.group(1)


def write_json_version(path: Path, version: str, lock: bool = False) -> bool:
    data = json.loads(path.read_text(encoding="utf-8"))
    changed = data.get("version") != version
    data["version"] = version
    if lock and isinstance(data.get("packages"), dict) and isinstance(data["packages"].get(""), dict):
        if data["packages"][""].get("version") != version:
            changed = True
        data["packages"][""]["version"] = version
    if changed:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return changed


def write_cargo_toml(version: str) -> bool:
    text = CARGO_TOML.read_text(encoding="utf-8")
    updated, count = re.subn(
        r'(?ms)^(\[package\]\r?\n(?:[^\[]*?^)?version\s*=\s*")[^"]+(")',
        rf'\g<1>{version}\g<2>',
        text,
        count=1,
    )
    if count != 1:
        raise ValueError("无法更新 Cargo.toml 的 [package] version")
    if updated == text:
        return False
    CARGO_TOML.write_text(updated, encoding="utf-8")
    return True


def write_cargo_lock(version: str) -> bool:
    text = CARGO_LOCK.read_text(encoding="utf-8")
    updated, count = re.subn(
        r'(?m)^(\[\[package\]\]\r?\nname = "assistant-shell"\r?\nversion = ")[^"]+(")',
        rf'\g<1>{version}\g<2>',
        text,
        count=1,
    )
    if count != 1:
        raise ValueError("无法更新 Cargo.lock 的 assistant-shell version")
    if updated == text:
        return False
    CARGO_LOCK.write_text(updated, encoding="utf-8")
    return True


def bump_pc(version: str) -> list[Path]:
    changed: list[Path] = []
    for path, is_lock in (
        (TAURI_CONF, False),
        (PACKAGE_JSON, False),
        (PACKAGE_LOCK, True),
    ):
        if write_json_version(path, version, lock=is_lock):
            changed.append(path)
    if write_cargo_toml(version):
        changed.append(CARGO_TOML)
    if write_cargo_lock(version):
        changed.append(CARGO_LOCK)
    return changed


def bump_android(version: str) -> list[Path]:
    changed: list[Path] = []
    for path, is_lock in ((MOBILE_PACKAGE, False), (MOBILE_PACKAGE_LOCK, True)):
        if write_json_version(path, version, lock=is_lock):
            changed.append(path)
    text = ANDROID_GRADLE.read_text(encoding="utf-8")
    updated, count = re.subn(
        r'^(\s*def\s+appVersionName\s*=\s*")[^"]+(")',
        rf'\g<1>{version}\g<2>',
        text,
        count=1,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise ValueError("无法更新 build.gradle 的 appVersionName")
    if updated != text:
        ANDROID_GRADLE.write_text(updated, encoding="utf-8")
        changed.append(ANDROID_GRADLE)
    return changed


def check_versions() -> dict[str, object]:
    """校验三端版本文件格式与内部一致性，并返回当前版本号摘要。"""
    server_ver = parse_semver(read_server_version())

    tauri = json.loads(TAURI_CONF.read_text(encoding="utf-8")).get("version", "")
    pc_ver = parse_semver(str(tauri))
    pkg = json.loads(PACKAGE_JSON.read_text(encoding="utf-8")).get("version", "")
    pkg_lock_data = json.loads(PACKAGE_LOCK.read_text(encoding="utf-8"))
    pkg_lock = pkg_lock_data.get("version", "")
    pkg_lock_root = (pkg_lock_data.get("packages") or {}).get("", {}).get("version", "")
    cargo = re.search(r'(?m)^version\s*=\s*"([^"]+)"', CARGO_TOML.read_text(encoding="utf-8"))
    lock = re.search(
        r'(?m)^name = "assistant-shell"\r?\nversion = "([^"]+)"',
        CARGO_LOCK.read_text(encoding="utf-8"),
    )
    pc_values = {
        "tauri.conf.json": str(tauri),
        "frontend/package.json": str(pkg),
        "frontend/package-lock.json": str(pkg_lock),
        "frontend/package-lock.json(packages[''])": str(pkg_lock_root),
        "Cargo.toml": cargo.group(1) if cargo else "",
        "Cargo.lock": lock.group(1) if lock else "",
    }
    if any(value != str(pc_ver) for value in pc_values.values()):
        raise SystemExit(f"PC 版本文件不一致：{pc_values}")

    android_ver = parse_semver(read_android_version())
    android_code = android_ver.android_version_code()
    m_pkg = json.loads(MOBILE_PACKAGE.read_text(encoding="utf-8")).get("version", "")
    m_lock_data = json.loads(MOBILE_PACKAGE_LOCK.read_text(encoding="utf-8"))
    m_lock = m_lock_data.get("version", "")
    m_lock_root = (m_lock_data.get("packages") or {}).get("", {}).get("version", "")
    android_values = {
        "build.gradle": str(android_ver),
        "mobile/package.json": str(m_pkg),
        "mobile/package-lock.json": str(m_lock),
        "mobile/package-lock.json(packages[''])": str(m_lock_root),
    }
    if any(value != str(android_ver) for value in android_values.values()):
        raise SystemExit(f"安卓版本文件不一致：{android_values}")

    return {
        "server_version": str(server_ver),
        "pc_version": str(pc_ver),
        "android_version": str(android_ver),
        "android_version_code": android_code,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="准备三端版本号、正式发布中性 tag 与分端代码 tag（不本地构建安装包）"
    )
    parser.add_argument("--server", help="后端目标版本（X.Y.Z 或 patch/minor/major；省略则保持不变）")
    parser.add_argument("--pc", help="PC 目标版本（X.Y.Z 或 patch/minor/major；省略则保持不变）")
    parser.add_argument("--android", help="安卓目标版本（X.Y.Z 或 patch/minor/major；省略则保持不变）")
    parser.add_argument("--notes", help="附注到正式发布 tag 的说明")
    parser.add_argument("--push", action="store_true", help="提交并打 tag 后推送 main 与本次 tag")
    parser.add_argument("--dry-run", action="store_true", help="只预览目标版本与 tag，不改文件")
    parser.add_argument("--check-versions", action="store_true", help="校验三端版本文件一致性")
    parser.add_argument("--validate-tag", help="CI 校验正式发布中性 tag 与三端版本一致性")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出校验结果")
    args = parser.parse_args()

    if args.check_versions:
        info = check_versions()
        if args.json:
            print(json.dumps(info, ensure_ascii=False))
        else:
            print(f"√ 版本配置一致：{info}")
        return 0

    if args.validate_tag:
        try:
            validate_release_tag_format(args.validate_tag)
            info = check_versions()
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        info["tag"] = args.validate_tag.strip()
        if args.json:
            print(json.dumps(info, ensure_ascii=False))
        else:
            print(f"√ 正式发布 tag 与版本配置一致：{info}")
        return 0

    current = check_versions()
    cur_server = parse_semver(str(current["server_version"]))
    cur_pc = parse_semver(str(current["pc_version"]))
    cur_android = parse_semver(str(current["android_version"]))

    next_server = resolve_version(cur_server, args.server)
    next_pc = resolve_version(cur_pc, args.pc)
    next_android = resolve_version(cur_android, args.android)
    next_android_code = next_android.android_version_code()

    run(["git", "fetch", "--tags", "origin"], check=False)
    existing_tags = git("tag", "--list").splitlines()
    existing_tag_set = {t.strip() for t in existing_tags}
    release_tag = compute_release_tag(existing_tags)

    code_tags: list[str] = []
    for name, flag, ver in (
        ("server", args.server, next_server),
        ("pc", args.pc, next_pc),
        ("android", args.android, next_android),
    ):
        tag_name = f"{name}-v{ver}"
        if flag is not None and tag_name not in existing_tag_set:
            code_tags.append(tag_name)

    print(
        f"后端：{cur_server} → {next_server} | "
        f"PC：{cur_pc} → {next_pc} | "
        f"安卓：{cur_android} → {next_android}（versionCode={next_android_code}）"
    )
    print(f"正式发布 tag：{release_tag}")
    print(f"分端代码 tag：{', '.join(code_tags) if code_tags else '（无新增）'}")
    if args.dry_run:
        return 0

    if git("status", "--porcelain").strip():
        raise SystemExit("工作区不干净，先提交或暂存其他修改再准备发布")
    if git("branch", "--show-current").strip() != "main":
        raise SystemExit("发布只允许在 main 分支准备")

    changed: list[Path] = []
    if write_server_version(str(next_server)):
        changed.append(SERVER_VERSION_FILE)
    changed.extend(bump_pc(str(next_pc)))
    changed.extend(bump_android(str(next_android)))
    unique = list(dict.fromkeys(changed))
    if unique:
        run(["git", "add", "--", *[str(path.relative_to(REPO_ROOT)) for path in unique]])
        run([
            "git",
            "commit",
            "-m",
            f"chore: 发布 {release_tag} (PC {next_pc} · 安卓 {next_android} · 后端 {next_server})",
        ])

    summary = args.notes or f"PC {next_pc} · 安卓 {next_android} · 后端 {next_server}"
    run(["git", "tag", "-a", release_tag, "-m", summary])
    for code_tag in code_tags:
        run(["git", "tag", "-a", code_tag, "-m", f"code tag {code_tag} ({release_tag})"])
    print(f"√ 已创建 tag：{', '.join([release_tag, *code_tags])}")

    if args.push:
        push_with_retry("HEAD:main")
        push_with_retry(release_tag, *code_tags)
        print(f"√ 已触发 GitHub Actions 正式发布：{release_tag}")
    else:
        refs = " ".join([release_tag, *code_tags])
        print(f"下一步核对后执行：git push origin HEAD:main && git push origin {refs}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
