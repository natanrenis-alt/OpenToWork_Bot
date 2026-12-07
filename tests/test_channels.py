"""Тесты скрапера t.me/s (синтетический HTML как у Telegram)."""
from app.tg_channels import parse_channel_html

PAGE = """<!DOCTYPE html>
<html><body>
<div class="tgme_channel_info_header"></div>
<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="test_jobs/101">
    <div class="tgme_widget_message_text js-message_text" dir="auto">
      <b>Senior Python Developer</b><br/>
      Удалённо, 3000-5000$<br/>
      Опыт Django от 3 лет<br/>
      <a href="https://t.me/hr_test_jobs">✅ Контакт для связи</a>
    </div>
    <time datetime="2026-12-07T10:00:00+00:00"></time>
  </div>
</div>
<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="test_jobs/100">
    <div class="tgme_widget_message_text js-message_text" dir="auto">
      Обычный пост без вакансии, просто привет подписчикам канала!
    </div>
    <time datetime="2026-12-06T10:00:00+00:00"></time>
  </div>
</div>
</body></html>"""


class TestParseChannelHtml:
    def test_posts_extracted(self):
        posts = parse_channel_html(PAGE)
        assert len(posts) == 2
        assert posts[0]["id"] == 101
        assert posts[0]["created_at"].startswith("2026-12-07")

    def test_contact_from_href_anchor(self):
        posts = parse_channel_html(PAGE)
        # контакт спрятан в href якоря «Контакт для связи» → дописан строкой
        assert "✉️ Контакт: @hr_test_jobs" in posts[0]["text"]
        assert "Senior Python Developer" in posts[0]["text"]

    def test_plain_post_kept(self):
        posts = parse_channel_html(PAGE)
        assert "привет подписчикам" in posts[1]["text"]

    def test_empty_html(self):
        assert parse_channel_html("") == []

    def test_garbage_never_crashes(self):
        assert parse_channel_html("<div><b>битый<html") is not None
