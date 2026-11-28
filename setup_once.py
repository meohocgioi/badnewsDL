"""Chạy 1 LẦN DUY NHẤT trên máy Windows của bạn để lấy 2 "chìa khoá" cho tool:

  1. TG_SESSION            - phiên đăng nhập Telegram (để gửi clip vào Saved Messages)
  2. DROPBOX_REFRESH_TOKEN - quyền ghi file vào Dropbox

Cách chạy (mở Command Prompt ở thư mục chứa file này):
    python setup_once.py
(file tự cài telethon + dropbox nếu máy chưa có; chạy lại thì tự bỏ qua phần đã xong)

Kết quả được ghi vào file  github_secrets.txt  -> copy từng dòng vào GitHub Secrets,
sau đó XOÁ file github_secrets.txt đi (TG_SESSION = toàn quyền tài khoản Telegram của bạn).
"""
import asyncio
import getpass
import importlib.util
import subprocess
import sys
import traceback
from pathlib import Path

OUT = Path(__file__).with_name("github_secrets.txt")


def ensure_packages() -> None:
    """Tự cài telethon / dropbox nếu máy chưa có."""
    missing = [p for p in ("telethon", "dropbox") if importlib.util.find_spec(p) is None]
    if missing:
        print(f"Đang cài thêm: {', '.join(missing)} ...")
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", *missing], check=True)


def load_saved() -> dict:
    """Đọc lại github_secrets.txt của lần chạy trước (để khỏi đăng nhập Telegram lại)."""
    if not OUT.exists():
        return {}
    lines = [l.strip() for l in OUT.read_text("utf-8").splitlines() if l.strip()]
    return dict(zip(lines[0::2], lines[1::2]))


def telegram_part() -> dict:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    print("\n=== 1/2  TELEGRAM ===")
    print("Lấy API ID / API HASH ở https://my.telegram.org  ->  API development tools")
    api_id = int(input("TG_API_ID   : ").strip())
    api_hash = input("TG_API_HASH : ").strip()
    print("Nhập số điện thoại dạng +84..., rồi nhập mã Telegram gửi về app (và mật khẩu 2 lớp nếu có).")

    def ask_password():
        print("\nTài khoản Telegram của bạn có bật Xác minh 2 bước (Two-Step Verification).")
        print("Hãy gõ MẬT KHẨU 2 LỚP của Telegram (không phải mã 5 số vừa nhận).")
        print("Lưu ý: khi gõ, màn hình KHÔNG hiện ký tự nào - đó là bình thường. Gõ xong bấm Enter.")
        while True:
            pw = getpass.getpass("Mật khẩu 2 lớp Telegram: ")
            if pw:
                return pw
            print("Bạn chưa gõ gì, thử lại nhé.")

    async def run():
        client = TelegramClient(StringSession(), api_id, api_hash)
        await client.start(
            phone=lambda: input("Số điện thoại (+84...): ").strip(),
            code_callback=lambda: input("Mã Telegram vừa gửi về app: ").strip(),
            password=ask_password,
        )
        me = await client.get_me()
        session = client.session.save()
        await client.send_message("me", "✅ bad.news saver đã đăng nhập thành công.")
        await client.disconnect()
        print(f"OK - đã đăng nhập Telegram: {me.first_name} (premium={bool(me.premium)})")
        return session

    session = asyncio.run(run())
    return {"TG_API_ID": str(api_id), "TG_API_HASH": api_hash, "TG_SESSION": session}


def dropbox_part() -> dict:
    import webbrowser
    from dropbox import DropboxOAuth2FlowNoRedirect

    print("\n=== 2/2  DROPBOX ===")
    print("Tạo app ở https://www.dropbox.com/developers/apps  (Scoped access, App folder),")
    print("tab Permissions tick: files.content.write, files.content.read, sharing.write  -> Submit.")
    app_key = input("DROPBOX_APP_KEY    : ").strip()
    app_secret = input("DROPBOX_APP_SECRET : ").strip()
    flow = DropboxOAuth2FlowNoRedirect(app_key, app_secret, token_access_type="offline")
    url = flow.start()
    print("\nMở link này, bấm Allow, rồi copy mã (access code) dán vào đây:\n" + url)
    try:
        webbrowser.open(url)
    except Exception:
        pass
    code = input("\nAccess code : ").strip()
    res = flow.finish(code)
    print("OK - Dropbox đã cấp quyền.")
    return {"DROPBOX_APP_KEY": app_key, "DROPBOX_APP_SECRET": app_secret,
            "DROPBOX_REFRESH_TOKEN": res.refresh_token}


def save(secrets: dict) -> Path:
    OUT.write_text("\n".join(f"{k}\n{v}\n" for k, v in secrets.items()), "utf-8")
    return OUT


if __name__ == "__main__":
    secrets = {}
    try:
        ensure_packages()
        secrets = load_saved()
        if secrets.get("TG_SESSION"):
            print("Telegram: đã đăng nhập ở lần chạy trước -> bỏ qua, chuyển sang Dropbox.")
        else:
            secrets.update(telegram_part())
            save(secrets)
        if not secrets.get("DROPBOX_REFRESH_TOKEN"):
            secrets.update(dropbox_part())
        out = save(secrets)
        print(f"\nXONG. Đã ghi {len(secrets)} secret vào: {out}")
        print("-> Thêm từng cái vào GitHub: repo > Settings > Secrets and variables > Actions > New repository secret")
        print("-> Thêm xong thì XOÁ file github_secrets.txt.")
    except KeyboardInterrupt:
        print("\nĐã huỷ.")
    except Exception as e:
        traceback.print_exc()
        print(f"\nCÓ LỖI: {e}")
        print("Chụp màn hình này gửi cho Claude, rồi chạy lại file là được.")
    input("\nBấm Enter để đóng...")
