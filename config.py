import os
from dotenv import load_dotenv

# Загружаем переменные окружения из .env
load_dotenv()

# Telegram Bot Token
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
# Прокси до api.telegram.org (напр. http://10.200.0.2:8888), если Telegram недоступен напрямую
TELEGRAM_PROXY = os.getenv("TELEGRAM_PROXY", "").strip() or None
# Список админов (ID через запятую в .env)
ADMIN_IDS = list(map(int, os.getenv("ADMIN_IDS", "").split(","))) if os.getenv("ADMIN_IDS") else []

# Judges who may enter any positive amount (no 3500 minimum and no 5000 standard check).
_special_raw = os.getenv("SPECIAL_JUDGE_IDS", "946719504")
SPECIAL_JUDGE_IDS = {
    int(part.strip())
    for part in _special_raw.split(",")
    if part.strip()
}
# Канал или чат для уведомлений (например, "-1001234567890" или "@your_channel")
CHANNEL_ID = os.getenv("CHANNEL_ID", "")
# Email админа для уведомлений о новых заявках (опционально)
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "")

def validate_config():
    """Валидация конфигурации при запуске"""
    errors = []
    
    if not BOT_TOKEN:
        errors.append("BOT_TOKEN не установлен")
    
    if not ADMIN_IDS:
        errors.append("ADMIN_IDS не установлен")
    
    if not CHANNEL_ID:
        errors.append("CHANNEL_ID не установлен")
    
    if errors:
        raise ValueError(f"Ошибки конфигурации: {', '.join(errors)}")

# Вызываем валидацию при импорте
try:
    validate_config()
except ValueError as e:
    print(f"❌ {e}")
    print("Проверьте файл .env и убедитесь, что все переменные установлены.")
    raise

# В рабочем каталоге запрещён автоматический откат на SQLite, включая запуск служебных скриптов.
DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("Укажите DATABASE_URL. Для тестов используйте отдельное хранилище.")
if (os.path.dirname(os.path.realpath(__file__)) == "/opt/judges_bot_v2" and
        DATABASE_URL != "postgresql+psycopg2://judges@/festivals?host=/var/run/postgresql&port=5432"):
    raise RuntimeError("На сервере требуется локальная PostgreSQL festivals и роль judges.")

# Другие настройки
MAX_JUDGES_PER_TOURNAMENT = 15  # По умолчанию 15 судей
MAX_MESSAGE_LENGTH = 4096       # Лимит символов в одном сообщении Telegram

# Веб-портал судей (для ссылок в боте)
WEB_PORTAL_URL = os.getenv("WEB_PORTAL_URL", "https://festsfs.ru")

# Настройки мониторинга
ENABLE_ERROR_MONITORING = True  # Включить мониторинг ошибок