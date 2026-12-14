# A1-Flex-Oracle.Script

Bộ script Python gọi trực tiếp **Oracle Cloud Infrastructure (OCI) Compute API** để tự động săn máy ảo Always Free **`VM.Standard.A1.Flex`** (ARM64) nhanh hơn và ít bị throttle hơn so với cách chạy qua Resource Manager / Terraform.

## Tính năng chính

- **Gọi trực tiếp OCI Compute API** (`launch_instance`): mỗi lần thử chỉ mất ~1–2 giây, kiểm soát backoff rõ ràng khi gặp `429 TooManyRequests`.
- **Chạy song song 3 cấu hình lệch pha (`run_all_parallel.py`)**:
  - `run_4c24g200g.py` — `4 OCPU / 24 GB RAM / 200 GB` (delay `0s`)
  - `run_2c12g50g.py` — `2 OCPU / 12 GB RAM / 50 GB` (delay `22s`)
  - `run_3c6g50g.py` — `3 OCPU / 6 GB RAM / 50 GB` (delay `44s`)
- **Tự dừng tất cả khi có 1 script thắng**: dùng file khóa `winner.lock` để 2 script còn lại dừng ngay, tránh tạo trùng nhiều máy.
- **Tự động nâng cấp tài nguyên sau khi tạo được máy nhỏ**: tự nâng Boot Volume lên **200 GB** (`update_boot_volume`) và nâng Shape lên **4 OCPU / 24 GB RAM** (`update_instance`).
- **Tự động phát hiện (Auto-Discovery)**: chỉ cần cấu hình `~/.oci/config`, script tự tìm Availability Domain, Public Subnet và bản Ubuntu 24.04 ARM mới nhất.
- **Thông báo Telegram (tùy chọn)**: gửi Public IP, Instance OCID và trạng thái nâng cấp ngay khi thành công.

---

## Yêu cầu

- Python **3.10+**
- Tài khoản Oracle Cloud Infrastructure (OCI) đã có sẵn ít nhất 1 **VCN + Public Subnet** (có thể tạo nhanh trong OCI Console bằng **Networking → Virtual Cloud Networks → Start VCN Wizard → Create VCN with Internet Connectivity**).
- Cặp SSH key cục bộ để đăng nhập VM sau khi tạo (nếu chưa có, chạy `ssh-keygen -t ed25519`).

---

## Hướng dẫn cài đặt & chèn OCI API Key

### Bước 1: Tạo OCI API Key trên Oracle Cloud Console

1. Đăng nhập **OCI Console**.
2. Bấm biểu tượng **Profile** (góc trên bên phải) → chọn **My profile** (hoặc **User Settings**).
3. Trong mục **Tokens and keys** (hoặc **API keys**), bấm **Add API key**.
4. Chọn **Generate API key pair**:
   - Bấm **Download private key** (lưu file `.pem` về máy, ví dụ `~/.oci/oci_api_key.pem`).
   - Bấm **Add**.
5. Copy toàn bộ đoạn **Configuration File Preview** hiện ra trên màn hình, có dạng:

```ini
[DEFAULT]
user=ocid1.user.oc1..aaaaaaaaxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
fingerprint=xx:xx:xx:xx:xx:xx:xx:xx:xx:xx:xx:xx:xx:xx:xx:xx
tenancy=ocid1.tenancy.oc1..aaaaaaaaxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
region=ap-singapore-1
key_file=<path to your private keyfile>
```

### Bước 2: Lưu API Key vào `~/.oci/config`

- **Windows:** tạo thư mục `C:\Users\<TenUser>\.oci\`, chép file `.pem` vào `C:\Users\<TenUser>\.oci\oci_api_key.pem`, rồi tạo file `C:\Users\<TenUser>\.oci\config` và dán nội dung ở Bước 1 vào, thay `key_file`:
  ```ini
  key_file=C:\Users\<TenUser>\.oci\oci_api_key.pem
  ```
- **Linux / macOS:** lưu key tại `~/.oci/oci_api_key.pem`, phân quyền bảo mật và tạo `~/.oci/config`:
  ```bash
  mkdir -p ~/.oci
  mv ~/Downloads/*.pem ~/.oci/oci_api_key.pem
  chmod 600 ~/.oci/oci_api_key.pem
  ```
  Và điền trong `~/.oci/config`:
  ```ini
  key_file=~/.oci/oci_api_key.pem
  ```
  Sau đó khóa quyền file config:
  ```bash
  chmod 600 ~/.oci/config
  ```

> **Mẹo nhiều tài khoản:** Bạn có thể thêm nhiều profile trong cùng file `~/.oci/config` (ví dụ `[DEFAULT]`, `[account2]`,...) rồi chọn profile tương ứng bằng trường `"oci_profile"` trong `config.json`.

### Bước 3: Cài đặt thư viện Python

```bash
git clone https://github.com/alexLe2802/A1-Flex-Oracle.Script.git
cd A1-Flex-Oracle.Script

python -m venv .venv
# Windows (PowerShell):
.\.venv\Scripts\Activate.ps1
# Linux / macOS:
source .venv/bin/activate

pip install -r requirements.txt
```

### Bước 4: Tạo file `config.json`

Copy từ file mẫu:

```bash
cp config.example.json config.json
```

Mở `config.json` và chỉnh các mục cần thiết:

```json
{
  "oci_config_file": "~/.oci/config",
  "oci_profile": "DEFAULT",
  "compartment_id": "",
  "availability_domain": "",
  "subnet_id": "",
  "image_id": "",
  "display_name": "a1-free-200gb",
  "ssh_public_key_path": "~/.ssh/id_ed25519.pub",
  "target_ocpus": 4,
  "target_memory_gb": 24,
  "target_boot_volume_gb": 200,
  "base_wait_seconds": 65,
  "jitter_max_seconds": 8,
  "rate_limit_base_wait_seconds": 90,
  "rate_limit_max_wait_seconds": 300,
  "telegram_bot_token": "",
  "telegram_chat_id": ""
}
```

- Để trống `compartment_id`, `availability_domain`, `subnet_id`, `image_id` nếu muốn script **tự động lấy** từ tài khoản OCI của bạn.
- Nếu muốn nhận thông báo Telegram, điền `telegram_bot_token` (từ `@BotFather`) và `telegram_chat_id` (từ `@userinfobot` hoặc `@getmyid_bot`). Nếu không dùng Telegram, cứ để trống `""`.

---

## Cách chạy

### Cách 1: Chạy song song 3 cấu hình (Khuyên dùng)

```bash
python run_all_parallel.py
```

- Script sẽ khởi chạy 3 worker lệch pha (`4C/24G/200G`, `2C/12G/50G`, `3C/6G/50G`).
- Ngay khi 1 worker tạo được máy, file `winner.lock` được tạo để 2 worker còn lại dừng ngay, sau đó worker thắng tự động nâng Boot Volume lên `200 GB` và Shape lên `4 OCPU / 24 GB RAM`.
- Theo dõi log gộp tại `oci_a1_launcher.log`.

### Cách 2: Chạy riêng từng worker

```bash
python run_4c24g200g.py
# hoặc
python run_2c12g50g.py
# hoặc
python run_3c6g50g.py
```

### Cách 3: Retry nâng cấp lên `4 OCPU / 24 GB / 200 GB` sau khi đã có máy nhỏ

Nếu máy đã tạo thành công ở cấu hình nhỏ nhưng lúc nâng cấp Shape gặp `Out of host capacity`, chạy lệnh sau để tiếp tục tự động nâng cấp ở nền:

```bash
python upgrade_instance.py --instance-id <INSTANCE_OCID>
```

---

## Mở rộng ổ đĩa lên đủ 200 GB trong Ubuntu

Sau khi Boot Volume được nâng từ `50 GB` lên `200 GB` trên OCI, đăng nhập SSH vào máy và chạy lệnh sau để hệ điều hành nhận đủ dung lượng:

```bash
sudo /usr/libexec/oci-growfs -y
df -h /
```

---

## Lưu ý bảo mật

- **Không bao giờ** commit `config.json`, file `.pem`, `.pub`, `.log`, hay `~/.oci/config` lên Git (các mẫu này đã được chặn sẵn trong `.gitignore`).
- Khi muốn chạy lại cho một máy mới sau lần chạy thành công trước đó, hãy xóa file `winner.lock` trước khi khởi động lại.

## License

MIT License — xem chi tiết tại [LICENSE](LICENSE).
