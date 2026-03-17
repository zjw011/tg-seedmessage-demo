import threading
import time
import webbrowser

from app import app  # Flask 实例


def open_browser_later():
    # 等待服务启动，再打开浏览器
    time.sleep(1.5)
    try:
        webbrowser.open("http://127.0.0.1:5000")
    except Exception:
        pass


if __name__ == "__main__":
    threading.Thread(target=open_browser_later, daemon=True).start()
    # 生产模式关闭 debug，防止自动重启多进程
    app.run(host="127.0.0.1", port=5000, debug=False)

