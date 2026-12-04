# Lumi AI

Trợ lý học tập AI chạy ngay trên trình duyệt: hỏi đáp, tạo flashcard và
trắc nghiệm tương tác, Pomodoro, mục tiêu học và lịch ôn tập 1-3-7 ngày.

## Chạy thử trên máy
Không mở trực tiếp file, hãy chạy qua máy chủ cục bộ:

    python3 -m http.server 8000

rồi mở http://localhost:8000/

## AI hoạt động thế nào
Mặc định dùng Puter: người dùng đăng nhập Puter (Google, Microsoft hoặc
Apple), chi phí AI tính vào tài khoản Puter của họ. Nội dung chat đi qua Puter.

## Gateway (tùy chọn)
Thư mục `gateway/` là máy chủ đăng nhập Google, giới hạn lượt và điều phối
nhiều model:

    cd gateway
    pip install -r requirements.txt
    cp .env.example .env    # rồi điền giá trị thật
    uvicorn main:app --port 8001

Không bao giờ đưa file `.env` lên GitHub.

## Lưu ý
AI có thể mắc sai sót, hãy đối chiếu với giáo trình.
