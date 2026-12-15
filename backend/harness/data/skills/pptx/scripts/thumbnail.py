#!/usr/bin/env python3
"""Render a deck to PNG pages with LibreOffice or Windows PowerPoint COM.

Two uses: the user (or VLM via `view_image`) gets something to eyeball, and a
successful render is proof the file actually opens in a real Office app — which
reading the XML back cannot tell you.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def _render_with_powerpoint_com(source: Path, outdir: Path) -> list[str]:
    """Use installed Microsoft PowerPoint on Windows via COM to export slide PNGs."""
    import pythoncom
    from win32com.client import DispatchEx

    pythoncom.CoInitialize()
    app = None
    pres = None
    try:
        app = DispatchEx("PowerPoint.Application")
        pres = app.Presentations.Open(str(source.resolve()), WithWindow=False, ReadOnly=True)
        made: list[str] = []
        for idx, slide in enumerate(pres.Slides, 1):
            target = outdir / f"{source.stem}-{idx:02d}.png"
            slide.Export(str(target.resolve()), "PNG", 1280, 720)
            made.append(target.name)
        return made
    finally:
        if pres is not None:
            try:
                pres.Close()
            except Exception:
                pass
        if app is not None:
            try:
                app.Quit()
            except Exception:
                pass
        pythoncom.CoUninitialize()


def main() -> None:
    ap = argparse.ArgumentParser(description="把 pptx 渲染成 PNG（每页一张）")
    ap.add_argument("source")
    ap.add_argument("-d", "--outdir", default="thumbnails")
    ap.add_argument("--timeout", type=int, default=120)
    args = ap.parse_args()

    source = Path(args.source)
    if not source.is_file():
        sys.exit(f"找不到文件：{source}")

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice and os.name == "nt":
        try:
            made = _render_with_powerpoint_com(source, outdir)
        except Exception as exc:
            sys.exit(f"未找到 LibreOffice，且调用本机 PowerPoint 导出失败（{exc}）。可跳过缩略图，直接用 read_pptx.py 核对。")
        print(f"已通过 PowerPoint 渲染到 {outdir}/：{', '.join(made)}")
        print("（渲染成功即说明这个文件能被真正的 Office 程序打开）")
        return

    if not soffice:
        sys.exit("找不到 LibreOffice（soffice）。安装 LibreOffice 后才能出缩略图；可跳过此步直接用 read_pptx.py 核对。")

    # LibreOffice writes its profile into HOME; the sandbox points HOME at the
    # workspace, so give it a scratch profile instead of littering.
    with tempfile.TemporaryDirectory() as profile:
        profile_uri = Path(profile).resolve().as_uri()
        done = subprocess.run(
            [soffice, "--headless", "--norestore",
             f"-env:UserInstallation={profile_uri}",
             "--convert-to", "pdf", "--outdir", str(outdir), str(source)],
            capture_output=True, text=True, timeout=args.timeout)
    if done.returncode != 0:
        sys.exit(f"LibreOffice 转换失败：{(done.stderr or done.stdout).strip()[:400]}")

    pdf = outdir / (source.stem + ".pdf")
    if not pdf.is_file():
        sys.exit("LibreOffice 没有产出 PDF，文件可能损坏")

    made = [pdf.name]
    pdftoppm = shutil.which("pdftoppm")
    if pdftoppm:
        subprocess.run([pdftoppm, "-png", "-r", "110", str(pdf),
                        str(outdir / source.stem)], check=False, timeout=args.timeout)
        made = sorted(p.name for p in outdir.glob(f"{source.stem}*.png")) or made

    print(f"已渲染到 {outdir}/：{', '.join(made)}")
    print("（渲染成功即说明这个文件能被真正的 Office 程序打开）")


if __name__ == "__main__":
    main()
