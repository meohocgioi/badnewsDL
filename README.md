# bad.news saver

Mỗi ngày một lần (08:41 sáng giờ Việt Nam) tool tự kiểm tra trang **https://bad.news/user/liked/username-meohocgioi**.
Có clip mới được bấm thích thì tool:

1. Tải clip về (chất lượng cao nhất, ghép thành `.mp4`).
2. Dịch tiêu đề sang **tiếng Anh** và thêm ngày clip được đăng trên bad.news, ví dụ
   `Everyone must be curious about ... - 2026-11-26`.
3. Lưu vào **Dropbox**: thư mục tên = tiêu đề đó, bên trong có `<tiêu đề>.mp4` và `cover.jpg`.
4. Gửi vào **Telegram › Saved Messages** của bạn, caption = tiêu đề đó.

Chạy trên GitHub Actions: không cần VPS, không cần bật máy.
Việc hẹn giờ do Cloudflare Worker `badnews-trigger` đảm nhận (lịch tự động của GitHub bỏ gần hết các lượt với repo này):
mỗi ngày Worker gọi GitHub chạy workflow, giống như bấm **Run workflow**. Mã của Worker lưu ở `cloudflare/trigger-worker.js`.
Nếu tool ngừng tự chạy: token `GH_TOKEN` trong Worker có thể đã hết hạn hoặc bị xoá, tạo token mới rồi dán lại.

---

## Cài đặt (làm 1 lần, khoảng 15 phút)

### Bước 1: Lấy API ID của Telegram
1. Vào https://my.telegram.org rồi đăng nhập bằng số điện thoại.
2. Chọn **API development tools** và tạo app (tên đặt tuỳ ý, Platform: Desktop).
3. Ghi lại **App api_id** và **App api_hash**.

### Bước 2: Tạo app Dropbox
1. Vào https://www.dropbox.com/developers/apps rồi bấm **Create app**.
2. Chọn **Scoped access**, sau đó **App folder**, và đặt tên, ví dụ `badnews-saver`.
   Clip sẽ nằm trong `Dropbox/Apps/badnews-saver/`.
3. Ở tab **Permissions**, tick `files.content.write`, `files.content.read`, `sharing.write` rồi bấm **Submit**.
4. Ở tab **Settings**, ghi lại **App key** và **App secret**.

### Bước 3: Chạy `setup_once.py` trên máy Windows
Mở Command Prompt ở thư mục chứa file rồi gõ:
```
pip install telethon dropbox
python setup_once.py
```
Nhập các thông tin nó hỏi: api_id, api_hash, số điện thoại `+84...`, mã Telegram gửi về, App key/secret Dropbox, rồi bấm Allow trên trang Dropbox và dán mã vào.
Xong, nó tạo file `github_secrets.txt` chứa 6 secret.

### Bước 4: Thêm secrets vào GitHub
Vào repo, chọn **Settings › Secrets and variables › Actions › New repository secret**, rồi thêm lần lượt:
`TG_API_ID`, `TG_API_HASH`, `TG_SESSION`, `DROPBOX_APP_KEY`, `DROPBOX_APP_SECRET`, `DROPBOX_REFRESH_TOKEN`.

Thêm xong thì **xoá file `github_secrets.txt`**.

### Bước 5: Chạy thử
Vào tab **Actions**, chọn **bad.news saver**, bấm **Run workflow**.
Từ đó trở đi, tool tự chạy mỗi ngày lúc 08:41; muốn lưu ngay thì bấm **Run workflow**.

---

## Ghi chú
- **Không tải trùng:** mọi clip đã xử lý được nhớ vĩnh viễn (kể cả khi bạn bỏ thích rồi thích lại).
  Cùng một video gốc nhưng đăng ở bài khác trên bad.news cũng bị bỏ qua.
- **Nhật ký:** file `log.csv` trong Dropbox (mở bằng Excel): ngày lưu, ngày đăng, tiêu đề tiếng Anh,
  tiêu đề gốc, trạng thái, link bad.news, thư mục Dropbox.
  Đừng xoá `_badnewsDL_state.json` — đó là "trí nhớ" của tool; xoá đi thì tool sẽ tải lại các clip đang trong mục likes.
- **Lần chạy đầu tiên** sẽ lưu tất cả clip đang có trong mục likes. Từ lần sau chỉ lưu clip mới.
- Clip trùng tiêu đề sẽ được lưu vào thư mục `<tiêu đề> [mã clip]`.
- Clip lớn hơn 2 GB (4 GB nếu có Telegram Premium) vượt giới hạn của Telegram. Khi đó Saved Messages chỉ nhận tiêu đề kèm link Dropbox.
- Nếu bad.news chặn bot, Telegram sẽ báo ⚠️ một lần, khi quét lại được sẽ báo ✅.
- Một clip lỗi 3 lần liên tiếp thì Telegram báo ❌ kèm link clip.
- `TG_SESSION` có **toàn quyền tài khoản Telegram** của bạn. Chỉ để nó trong GitHub Secrets và không chia sẻ cho ai.
  Muốn thu hồi: vào Telegram, chọn Settings › Devices, rồi kết thúc phiên lạ.
- Repo để **Public** để GitHub Actions chạy miễn phí không giới hạn phút. Danh sách clip đã lưu nằm trong Dropbox
  (`_badnewsDL_state.json` trong app folder), log trên GitHub không ghi tiêu đề, link hay mã clip.
  Muốn đổi tài khoản bad.news thì thêm secret `BADNEWS_USER` (ví dụ `username-abc`).
