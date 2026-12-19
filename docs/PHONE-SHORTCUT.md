# Talk to your agent from your phone (iPhone Shortcuts, Android)

No app to install from a store, no developer account: the built-in Shortcuts app on the iPhone, or a
small HTTP app on Android (see [Android](#android)), sends what you say to your own agent and reads the
answer aloud. The phone only relays; everything runs on your server.

## Before you start

1. Tailscale on the server and on the iPhone, both in the same tailnet. On the iPhone, turn on
   **VPN On Demand** in the Tailscale app, so the shortcut can reach the server without opening the app.
2. On the server:
   ```
   personal-agent devices add iphone      # copy the printed token (shown only once)
   ```
   Set `PA_CHAT_DEVICES=on`, restart `serve`, then share it in your tailnet:
   ```
   tailscale serve status                 # see what is already shared, do not overwrite it
   tailscale serve --bg --https=8787 http://127.0.0.1:8787
   ```
   This shares the agent on its own HTTPS port (`https://<machine>.<tailnet>.ts.net:8787`) and leaves
   port 443 alone, which may already serve something else. Undo: `tailscale serve --https=8787 off`.
3. Check from a device in your tailnet: `https://<machine>.<tailnet>.ts.net:8787/chat` must answer
   **401** without a token (404 means `PA_CHAT_DEVICES` is off, the request did not come through
   `tailscale serve`, or the phone is a tagged device: Tailscale sends no identity for tagged devices,
   so keep the phone a normal user device).

## Build the shortcut

In the Shortcuts app, new shortcut, name it what you want to say after "Hey Siri" (for example
"Agent"). Add these actions:

1. **Dictate Text** (language: yours).
2. **Get Contents of URL**
   - URL: `https://<machine>.<tailnet>.ts.net:8787/chat`
   - Method: `POST`
   - Headers: `Authorization` = `Bearer <your device token>`, `Content-Type` = `application/json`
   - Request Body: JSON, one field `text` = *Dictated Text*
3. **Get Dictionary Value** for key `reply` from *Contents of URL*.
4. **Speak Text**: *Dictionary Value* (or **Show Result** to read it).

When you share the shortcut, mark the token field as an **import question**: Apple then clears it,
so the token does not travel with the shortcut.

## Long answers

The agent waits up to 25 seconds. If the answer takes longer, the reply has no `reply` but an `id`.
Add an **If** after step 3: when there is no `reply`, call **Get Contents of URL** again with
`GET https://<machine>.<tailnet>.ts.net:8787/chat/<id>?wait=25` and the same `Authorization` header.
A reply can be fetched once and is kept for 10 minutes.

If the answer has neither `reply` nor `id`, show its `error` field: at most 10 messages a minute per
phone, and too many open replies (at most 8 per phone, 20 in total) or a full queue answer the same way.
Fetching a reply frees its slot.

## Android

The server side is the same: `POST /chat` with the device token, `GET /chat/<id>?wait=25` for long
answers. On the phone Tailscale must stay connected: set it as **Always-on VPN** and give it battery
setting "no restrictions" (some Android versions also need "background autostart"; menu names vary).

**HTTP Shortcuts** (free, from F-Droid) is the simplest client:

1. New shortcut, method `POST`, URL `https://<machine>.<tailnet>.ts.net:8787/chat`, header
   `Authorization` = `Bearer <your device token>`, body JSON `{"text": "{text}"}` with a **text input
   variable** `text` (dictate with the microphone of your keyboard).
2. Run it in the foreground, **not headless**: a headless shortcut does not wait for the answer.
3. Script on success: parse the body (`JSON.parse(response.body)`); if it has `reply`, read it with
   `speak(reply, 'de')`; if it only has `id`, start a second shortcut with
   `GET …/chat/<id>?wait=25` and the same header. If it has neither, show its `error`.
4. Start it from a quick-settings tile or install it as an app on the home screen.

**Tasker** gives a full voice path without typing: make it the default assistant and use the
"Assistance Request" event → *Get Voice* → *HTTP Request* (header `Authorization:Bearer <token>`,
timeout 30 seconds) → *Say*. The long press then opens Tasker instead of Gemini.

Whatever app you use: the request timeout must be at least 30 seconds (the agent waits up to 25), and
**never turn on "Trust Any Certificate"**: `tailscale serve` has a valid certificate, so the option only
hides a wrong address. Fill the text from an input dialog, not from a deep-link parameter: an app that
can start the shortcut by link could otherwise send its own text.

## Safety

- The token can only chat. It cannot approve anything: actions that need an approval are refused and
  the answer says where to approve (chat, Telegram or the approval page).
- Lost the phone? `personal-agent devices revoke iphone` and the token stops working at once.
- Never use Tailscale Funnel for `/chat`: without the tailnet identity header the agent answers 404.
- Never dictate a PIN: text that looks like one is not handled, and the answer says so.
- Exports and cloud backups of shortcut apps (Shortcuts, HTTP Shortcuts, Tasker, MacroDroid) contain the
  token in plain text: remove it before you share an export. After a leak:
  `personal-agent devices revoke <name>`.
- Not yet verified on a real iPhone: running while the phone is locked, when dictation stops, and the
  longest wait the shortcut accepts. Not yet verified on a real Android phone either: the timeout of
  HTTP Shortcuts, and whether Gemini's "open <app>" finds a shortcut installed as an app. Test these
  once before relying on it.
