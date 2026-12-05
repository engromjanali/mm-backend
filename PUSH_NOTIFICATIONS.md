Notifications

Every notification is a saved `Notification` row per recipient (`AuthManagement/notifications.py`), created through `notify(...)`, and pushed straight to that user's registered devices after the surrounding transaction commits. A row records what happened (`type`, e.g. `notice.created`), what it is about (`entity_type` + `entity_id`), the season and mess, the actor, and `params` for the app to localize. Push text is English until users have a language setting.

- **Recipients** are the active, not-left members of the notification's season whose account is active. A member currently viewing another season is still notified; the app switches season when they tap it. The actor never gets a notification about their own action. Pass `recipients` to target specific members (still limited to that season).
- **Dedupe**: a repeated `dedupe_key` is skipped per user (notices use `notice:<id>`). Without a key every call notifies again.
- **Delivery** is direct (`messaging.send_each`, 500 per batch), not through topics: a topic can be joined by any client, and a notification can carry one member's amounts. Tokens the provider reports as unregistered are removed. Failures are logged without failing the action that caused the notification; there is no retry queue.
- **Push data**: `notification_id`, `notification_type`, `season_id`. Notices also send `type=notice` and `notice_id`, which apps released before this change read; remove them once those apps are retired.
- **Opening**: `POST /api/v1/user/notifications/<id>/open` marks it read and returns `status` (`ready`, `change_season` or `unavailable`), the app `route`, and the target `season_id`, `mess_id` and `membership_id`. For `change_season` the app switches to that season (`POST /api/v1/user/membership/switch`), then goes to `route`. `unavailable` carries a readable `reason`. A new kind of notification only needs a `notify(...)` call and a destination registered with `@destination(entity_type, label)`.

Settings, reading and keeping

- `GET` / `PATCH /api/v1/user/notifications/settings` (`{category, enabled}`) turns push off per category: `notice`, `meal` (meals and meal requests), `money` (deposits, funds, costs), `poll`, `season`. A muted kind is still saved to the inbox. Join, role and member news can't be muted.
- `POST /api/v1/user/notifications/read-all` marks the caller's notifications read.
- Read notifications older than 90 days and any older than 180 days are deleted by the nightly `expire-invites-and-requests` cron (no extra scheduled job).

Silent pushes

Cost notifications are delivered without sound or vibration: on Android through the app's `quiet` channel (normal priority), on iOS as `interruption-level: passive`. Their push data carries `silent=true` so the open app shows them quietly too. An app released before the channel existed shows them on its default channel, with sound.

Dates and times

The API writes every date and time in UTC ending in `Z` (`mm_backend/api_format.py`). A calendar date is that day's midnight, `2026-12-05T00:00:00Z`; clients read the day as written, without converting its zone.

Browser (web) push

1. In the Firebase console, Project settings → Cloud Messaging → Web Push certificates, generate a key pair. Paste the **public** key into `AppConstants._webPushPublicKey` in the app (a build can override it with `--dart-define=FIREBASE_VAPID_KEY=<key>`). Without it the web app has no push and doesn't load Firebase.
2. Set `WEB_APP_URL` on the backend to the web app's `https://` address, so a tapped notification opens `/notifications?notification_id=<id>` there. Without it browser pushes carry no link.
3. The app serves `web/firebase-messaging-sw.js` at its root, which shows pushes while no tab is in front. A tab in front shows an in-app message instead (nothing for silent kinds).
4. Permission is only asked from the "Enable" button in notification settings. iPhone and iPad receive web push only for an app added to the Home Screen (iOS 16.4+). Browsers need https (localhost works for testing).

Events that notify

| Event (`type`) | Receivers | App route |
| --- | --- | --- |
| `notice.created` | the season's members | `/notices/<id>` |
| `meal.added`, `meal.updated`, `meal.deleted` | the member whose meals changed | `/meals/mine` |
| `deposit.added`, `deposit.updated`, `deposit.deleted` | the member the deposit belongs to | `/deposits` |
| `fund.added` | the season's members | `/funds` |
| `cost.added`, `cost.updated`, `cost.deleted` (every entry and change, **silent push**) | the season's members | `/costs` |
| `poll.created`, `poll.closed`, `poll.cancelled` | the season's members | `/polls/<id>` |
| `meal_request.opened`, `meal_request.closed` | the season's members | `/meals/request` |
| `join.approved` | the person who asked | `/mess` |
| `join.rejected` | the person who asked (not a member) | `/mess/join/requests` |
| `role.acting_assigned`, `role.acting_removed`, `role.manager` | the member concerned | `/mess` |
| `member.enabled` | the member concerned | `/mess` |
| `member.disabled` | the member concerned | none; opening explains why |
| `season.created` (also by the scheduled job) | the new season's members | `/` |
| `season.ended` | the season's members | `/season-summary` |

A poll or meal request that merely reaches its deadline notifies nobody.

Saving a meal without changing its counts notifies nobody.

Notice notifications

A newly created notice notifies the manager's selected season through `notify_notice_created` (title `New Notice`; body: the notice title, long UTF-8 titles shortened to fit FCM payload limits). Updates and pins do not notify again.

Setup:

1. Install backend requirements and run `python manage.py migrate`.
2. Set `FIREBASE_SERVICE_ACCOUNT_JSON` locally and on Vercel to the same base64-encoded service-account JSON for the mobile app's Firebase project. Generate it using the command in `.env.example`; paste its output without quotes. Plain JSON and JSON-encoded strings remain supported. Base64 is encoding, not encryption; keep the real value and key file secret and out of committed source. No key file path is needed at runtime. If the variable is empty, Firebase falls back to Application Default Credentials. Enable the Firebase Cloud Messaging API.
3. On iOS, upload the APNs authentication key in Firebase and use a provisioning profile with Push Notifications enabled. Install updated Flutter/CocoaPods dependencies before building.
4. Test on a configured Android/iOS device, grant notification permission, log in, and publish a notice as manager. Verify active members receive it, then disable a member and publish again while that member's app is closed; they should receive nothing new.

The mobile app registers its device token (`POST /api/v1/auth/push-device`) on login, profile changes, startup and resume, and retries after 5 seconds, backing off to a maximum of 60 seconds while the app is active. Retries stop on backgrounding, logout and disposal. The backend only saves the token for the signed-in user (a shared phone moves to whoever signed in last) and answers `{"topics": []}`, which older apps expect. Topics are not used. Logout removes the device and invalidates its FCM token. Tokens are redacted in request logs, and a token the provider reports as unregistered is removed when a push is sent.

Delivery is best effort: provider failures are logged without failing the action; there is no background retry queue. Android foreground messages display system notifications through the local notifications plugin; iOS uses native foreground presentation. No in-app snackbar is shown. Foreground notifications also preserve notice-detail tap navigation when tapped after the app is closed. Tapping a push opens `/notifications?notification_id=<id>` in the app (older `notice_id` pushes still work), including background and terminated launches; startup checks and login are preserved. The app calls the open endpoint, switches season when needed (showing which mess and season it switched to), then goes to the returned `route`. It follows only routes it lists in `notification_destination.dart`. Desktop app push is not supported; browser push is described below.

The service account used by the key needs permission to send messages (`cloudmessaging.messages.create`, for example through the Firebase Cloud Messaging API Admin role) on the Firebase project in Google Cloud IAM. Role reference: https://docs.cloud.google.com/iam/docs/roles-permissions/firebasecloudmessaging

Flutter notification lifecycle handling lives in `lib/core/helpers/notification_helper.dart` (`NotificationHelper`): payload validation, foreground system display, local/FCM notification taps, background-open events, terminated launch destinations, and listener cleanup. `main.dart` initializes/starts/disposes the helper; `AppRoutes` only defines routes. FCM itself displays notification payloads in the background.
