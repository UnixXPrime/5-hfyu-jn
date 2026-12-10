BEGIN IMMEDIATE;
CREATE TABLE known_chats (chat_id INTEGER PRIMARY KEY, title TEXT);
INSERT INTO known_chats (chat_id)
SELECT chat_id FROM chat_settings UNION SELECT chat_id FROM activities
UNION SELECT chat_id FROM actions UNION SELECT chat_id FROM recent_messages
UNION SELECT chat_id FROM warnings UNION SELECT chat_id FROM restrictions
UNION SELECT new_chat_id FROM chat_migrations
EXCEPT SELECT old_chat_id FROM chat_migrations;
PRAGMA user_version = 2;
COMMIT;
