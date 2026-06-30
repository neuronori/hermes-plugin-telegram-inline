telegram-inline
===============

Inline-режим Telegram для Hermes. Пишешь @твойбот <вопрос> в любом чате,
жмёшь карточку - и ответ агента подставляется на место плейсхолдера прямо
в том же сообщении.

Как работает (две фазы)
-----------------------
Telegram требует ответить на inline_query за ~10 секунд, а агент столько не
успевает. Поэтому:

  1. inline_query         -> моментально возвращается карточка-плейсхолдер
                             ("Hermes is thinking...").
  2. chosen_inline_result -> карточку нажали, плейсхолдер уже висит в чате;
                             плагин гоняет агента и через editMessageText
                             вписывает настоящий ответ поверх плейсхолдера.

Auth fail-closed: используется тот же путь, что и у callback-кнопок адаптера
(_is_callback_user_authorized -> TELEGRAM_ALLOWED_USERS -> deny). Inline-запрос
может прийти от любого пользователя в любом чате, так что без этой проверки
кто угодно гонял бы твоего агента за твой счёт.

Плагин патчит живой TelegramAdapter (а не поднимает второй адаптер: два
поллера на один токен дают Telegram 409). Патч переживает hermes update.


Установка
=========

1. Поставить плагин из этого репозитория:

     hermes plugins install neuronori/hermes-plugin-telegram-inline

   Установщик клонирует репо в ~/.hermes/plugins/telegram-inline/.
   Флаг --enable включит плагин сразу без вопроса:

     hermes plugins install neuronori/hermes-plugin-telegram-inline --enable

2. Если ставил без --enable, включи вручную:

     hermes plugins enable telegram-inline

   Проверить, что плагин виден и включён:

     hermes plugins list

3. Включить inline-режим у самого бота через BotFather (это делается один раз
   и руками - плагин за тебя это сделать не может):

     - открой @BotFather в Telegram
     - /setinline -> выбери своего бота
     - задай placeholder-подсказку, например: "Спроси Hermes..."

   Без этого Telegram вообще не будет слать боту inline_query.

4. Перезапустить gateway, чтобы плагин загрузился и навесил патч:

     hermes gateway restart

   ВНИМАНИЕ: если Hermes крутится как сервис gateway, рестарт на пару секунд
   роняет текущую сессию. Это нормально.


Проверка
========

После рестарта в логе должно быть:

     grep -i telegram-inline ~/.hermes/logs/gateway.log

   Ждёшь строчку:
     telegram-inline: handlers registered on live Application

Затем в любом чате набери:

     @твойбот привет

   Появится карточка "Ask Hermes" - жми её. Плейсхолдер "Hermes is thinking..."
   через секунду-другую заменится реальным ответом.


Что нужно для работы
====================
- Hermes с настроенным и подключённым Telegram-адаптером (бот-токен).
- TELEGRAM_ALLOWED_USERS (или runner-auth) настроен - иначе inline отвечает
  отказом всем.
- Inline-режим включён в BotFather (/setinline).


Если не работает
================
- Карточка не появляется      -> inline не включён в BotFather (/setinline).
- Карточка есть, ответа нет    -> проверь auth: твой user_id в
                                  TELEGRAM_ALLOWED_USERS? Смотри лог gateway.
- В логе нет строки про
  "handlers registered"        -> плагин не включён (hermes plugins list)
                                  или gateway не перезапущен.
- Ответ приходит, но без
  таблиц/разметки               -> rich-режим недоступен у бота, плагин
                                  откатывается на MarkdownV2, потом на plain.


Лицензия
========
0BSD. См. файл LICENSE.
