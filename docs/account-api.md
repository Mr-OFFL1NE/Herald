# Telegram API credentials per account

Herald uses the shared `TG_API_ID` and `TG_API_HASH` unless an account has a
private `*.session.api` file. In the private admin chat, open the account's
API action, then send the ID and hash together. A reply to another message
is ignored for credential entry. Herald requests deletion before using the
message. Telegram still transports the message.

Herald disconnects the selected account and tries the proposed settings
with its existing session. It checks that Telegram reports the session as
authorized and that the returned user ID matches the stored account. It
changes the sidecar only after those checks succeed. A rejected or cancelled
attempt leaves the previous file intact and attempts reconnection with it.
Resetting to the shared settings follows the same procedure.

Telegram's [connection initialization](https://core.telegram.org/method/initConnection)
uses the application ID. The [login code request](https://core.telegram.org/method/auth.sendCode)
uses both the ID and hash. An existing authorized session can therefore
confirm that the connection works and belongs to the expected account
without independently proving the hash valid. Herald does not request
login codes or log out the account to test credentials.

Keep the `0600` sidecar with its session in protected server backups.
The Telegram database export contains SQLite data only. Standard release
rollback keeps the live session and sidecar files. An explicit full-data
recovery restores the sidecar files from the same backup as the sessions.
