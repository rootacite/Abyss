#!/usr/bin/env python3
"""
Install (or uninstall) the Abyss Media Manager .desktop launcher and icon.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

APP_ID = "abyss-media-manager"
APP_NAME = "Abyss Media Manager"
APP_NAME_ZH = "Abyss 媒体管理器"
APP_COMMENT = "Manage and upload Abyss videos and comics"
APP_COMMENT_ZH = "管理并上传 Abyss 视频和漫画图集"


def desktop_exec_arg(value: str) -> str:
    if re.search(r'[\s"\'\\`$]', value):
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("`", "\\`")
            .replace("$", "\\$")
        )
        return f'"{escaped}"'
    return value


def find_icon_source(repo_root: Path) -> Path | None:
    for name in ("abyss.png", "abyss_clip.png"):
        candidate = repo_root / name
        if candidate.is_file():
            return candidate
    return None


def install_icon(source: Path, icons_root: Path) -> Path:
    target_dir = icons_root / "hicolor" / "256x256" / "apps"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{APP_ID}.png"
    try:
        from PIL import Image
        with Image.open(source) as raw:
            img = raw.convert("RGBA")
            px = img.load()
            w, h = img.size
            # The repository logo has a solid white background; make it transparent
            # so the launcher icon blends with dark/light desktop panels.
            for y in range(h):
                for x in range(w):
                    r, g, b, a = px[x, y]
                    mn = min(r, g, b)
                    mx = max(r, g, b)
                    if mn > 235 and mx - mn < 8:
                        px[x, y] = (r, g, b, 0)
                    elif mn > 210:
                        alpha = int(max(0, min(255, (240 - mn) * 255 / 30)))
                        px[x, y] = (r, g, b, alpha)

            bbox = img.getchannel("A").point(lambda v: 255 if v > 8 else 0).getbbox()
            if bbox:
                img = img.crop(bbox)
            side = max(img.width, img.height)
            pad = max(1, int(side * 0.06))
            side += pad * 2
            canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
            canvas.paste(img, ((side - img.width) // 2, (side - img.height) // 2), img)
            canvas = canvas.resize((256, 256), Image.Resampling.LANCZOS)
            canvas.save(target, "PNG")
    except Exception:
        shutil.copy2(source, target)
    return target


def build_desktop_entry(python_exe: str, script_path: Path, working_dir: Path, icon_path: Path) -> str:
    exec_line = f"{desktop_exec_arg(python_exe)} {desktop_exec_arg(str(script_path))}"
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        "Version=1.0",
        f"Name={APP_NAME}",
        f"Name[zh_CN]={APP_NAME_ZH}",
        f"Comment={APP_COMMENT}",
        f"Comment[zh_CN]={APP_COMMENT_ZH}",
        f"Exec={exec_line}",
        f"Path={working_dir}",
        f"Icon={icon_path}",
        "Terminal=false",
        "Categories=AudioVideo;",
        "StartupNotify=true",
        f"StartupWMClass={APP_ID}",
        "",
    ]
    return "\n".join(lines)


def run_refresh_commands() -> None:
    commands = [
        ["update-desktop-database", str(Path.home() / ".local/share/applications")],
        ["gtk-update-icon-cache", "-f", "-t", str(Path.home() / ".local/share/icons/hicolor")],
        ["kbuildsycoca6"],
        ["kbuildsycoca5"],
    ]
    for cmd in commands:
        exe = shutil.which(cmd[0])
        if not exe:
            continue
        try:
            subprocess.run([exe, *cmd[1:]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        except Exception:
            pass


def desktop_dir() -> Path:
    try:
        out = subprocess.check_output(["xdg-user-dir", "DESKTOP"], text=True, stderr=subprocess.DEVNULL).strip()
        if out:
            return Path(out)
    except Exception:
        pass
    return Path.home() / "Desktop"


def install(uninstall: bool = False) -> int:
    script_dir = Path(__file__).resolve().parent
    project_root = script_dir.parent
    repo_root = project_root.parent
    script_path = script_dir / "abyss-media-manager.py"
    if not script_path.is_file():
        print(f"Error: media manager script not found: {script_path}", file=sys.stderr)
        return 1

    apps_dir = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "applications"
    apps_dir.mkdir(parents=True, exist_ok=True)
    desktop_file = apps_dir / f"{APP_ID}.desktop"
    user_desktop = desktop_dir()
    desktop_copy = user_desktop / f"{APP_ID}.desktop"
    icons_root = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "icons"
    icon_path = icons_root / "hicolor" / "256x256" / "apps" / f"{APP_ID}.png"

    if uninstall:
        for p in (desktop_file, desktop_copy, icon_path):
            try:
                if p.exists() or p.is_symlink():
                    p.unlink()
                    print(f"Removed: {p}")
            except Exception as e:
                print(f"Warning: failed to remove {p}: {e}", file=sys.stderr)
        run_refresh_commands()
        return 0

    icon_source = find_icon_source(repo_root) or find_icon_source(project_root)
    if icon_source is None:
        raise SystemExit(f"Error: icon source not found under {repo_root} or {project_root}")
    installed_icon = install_icon(icon_source, icons_root)

    python_exe = sys.executable or "/usr/bin/python3"
    content = build_desktop_entry(python_exe, script_path, script_dir, installed_icon)

    for target in (desktop_file,):
        target.write_text(content, encoding="utf-8")
        os.chmod(target, 0o755)
        print(f"Installed: {target}")

    if user_desktop.is_dir():
        desktop_copy.write_text(content, encoding="utf-8")
        os.chmod(desktop_copy, 0o755)
        print(f"Installed: {desktop_copy}")
        gio = shutil.which("gio")
        if gio:
            try:
                subprocess.run(
                    [gio, "set", str(desktop_copy), "metadata::trusted", "true"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                )
            except Exception:
                pass
    else:
        print(f"Desktop directory not found, skipped desktop icon copy: {user_desktop}")

    print(f"Installed icon: {installed_icon}")
    print(f"Exec: {python_exe} {script_path}")
    run_refresh_commands()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Install Abyss Media Manager desktop launcher")
    parser.add_argument("--uninstall", action="store_true", help="Remove installed launcher and icon")
    args = parser.parse_args()
    return install(uninstall=args.uninstall)


if __name__ == "__main__":
    sys.exit(main())
