"""Проверки разбора ссылок (без OCR): python3 test_link_lib.py"""
import link_lib as L

assert L.normalize_url("vagapoff.ru/kurs?a=1") == "https://vagapoff.ru/kurs?a=1"
assert L.normalize_url("https://t.me/vagapoff_bot") == "https://t.me/vagapoff_bot"
assert L.normalize_url("hello world") is None
assert L.normalize_url("instagram.com") is None
assert L.normalize_url("file.exe") is None
assert L.urls_in_text("Читай на my-site.com/abc, или t.me/x_bot") == ["https://my-site.com/abc", "https://t.me/x_bot"]
assert L.urls_in_text("почта me@mail.ru") == []
a = L.ask_id_for("123", "u")
assert len(a) == 10 and a == L.ask_id_for("123", "u") and a != L.ask_id_for("124", "u")
area = L.sticker_area((100, 1200, 500, 1280))
assert 0 < area["x_percentage"] < 100 and 0 < area["width_percentage"] <= 95
print("ok")
