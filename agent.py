import os
import requests
from openai import OpenAI

# ================= CONFIGURATION =================
# Укажите свои ключи (или задайте их как переменные окружения в Render)
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "YOUR_OPENAI_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv(
    "TELEGRAM_BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN"
)
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "YOUR_TELEGRAM_CHAT_ID")

# Ваши критерии поиска
MAX_BUDGET = 2200  # CAD в месяц
MIN_AREA_M2 = 100  # квадратных метров
# =================================================

client = OpenAI(api_key=OPENAI_API_KEY)


def send_telegram_alert(message):
  """Отправляет уведомление в ваш Telegram-бот"""
  url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
  payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"}
  try:
    response = requests.post(url, json=payload)
    return response.json()
  except Exception as e:
    print(f"Ошибка отправки в Telegram: {e}")


def evaluate_listing_with_ai(listing_text):
  """Использует LLM для анализа текста объявления и проверки параметров"""
  prompt = f"""
    Проанализируй текст объявления об аренде коммерческой недвижимости в Монреале.
    Твоя задача — проверить соответствие строгим критериям:
    1. Максимальная цена: до {MAX_BUDGET} CAD в месяц (включай налоги/доп. платежи, если они указаны).
    2. Площадь: не менее {MIN_AREA_M2} квадратных метров (100 кв.м ≈ 1076 кв.футов).
    3. Возможность использования: помещение потенциально подходит для религиозной общины/церкви (нет жестких запретов на шум или собрания людей, это не ресторан или узкоспециализированный склад с ограничениями).

    Текст объявления:
    \"\"\"{listing_text}\\"\"\"

    Верни ответ строго в формате JSON без лишнего текста:
    {{
        "is_suitable": true или false,
        "price_cad": число или null,
        "area_m2": число или null,
        "address": "найденный адрес или 'Не указан'",
        "reason": "краткое объяснение, почему подходит или нет"
    }}
    """

  try:
    response = client.chat.completions.create(
        model="gpt-4o",
        messages=[{
            "role": "system",
            "content": (
                "Ты точный аналитик недвижимости. Отвечай только валидным"
                " JSON."
            ),
        }, {"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
    )
    import json

    return json.loads(response.choices[0].message.content)
  except Exception as e:
    print(f"Ошибка при обращении к OpenAI: {e}")
    return {"is_suitable": False}


# === ПРИМЕР РАБОТЫ АГЕНТА ===
if __name__ == "__main__":
  sample_listing = """
        Commercial space for rent in Ahuntsic, Montreal. 
        Great open space hall, ideal for community or office use. 
        Area: 120 square meters (approx 1290 sq ft). 
        Price: $2,000 / month. 
        Walking distance to Henri-Bourassa metro station (8 minutes).
    """

  print("🤖 AI-агент анализирует объявление...")
  analysis = evaluate_listing_with_ai(sample_listing)

  if analysis.get("is_suitable"):
    alert_text = (
        "📍 *Найден подходящий объект под церковь!*\n\n"
        f"🏠 **Адрес:** {analysis.get('address')}\n"
        f"💰 **Цена:** ${analysis.get('price_cad')} CAD/мес\n"
        f"📐 **Площадь:** {analysis.get('area_m2')} кв.м\n"
        f"💡 **Анализ:** {analysis.get('reason')}"
    )
    send_telegram_alert(alert_text)
    print("✅ Объект подошел! Уведомление отправлено в Telegram.")
  else:
    print(f"❌ Объект отклонен AI. Причина: {analysis.get('reason')}")