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

Events that notify

| Event (`type`) | Receivers | App route |
| --- | --- | --- |
| `notice.created` | the season's members | `/notices/<id>` |
| `meal.added`, `meal.updated`, `meal.deleted` | the member whose meals changed | `/meals/mine` |
| `deposit.added`, `deposit.updated`, `deposit.deleted` | the member the deposit belongs to | `/deposits` |
| `fund.added` | the season's members | `/funds` |
| `cost.added` | the season's members, at most one a day | `/costs` |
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
4. Test on a configured Android/iOS device, grant notification permission, log in, and publish a notice as manager. Verify active members receive it, then disable/leave a member and publish again while that member's app is closed.

The mobile app registers on login, profile changes, startup and resume; refreshed registration tokens are synchronized. Failed registration and invalid topic responses preserve the last confirmed topics and retry after 5 seconds, backing off to a maximum of 60 seconds while the app is active. Retries stop on backgrounding, logout and disposal; resume triggers another sync. Before the first successful registration, no topic subscription is assumed. Subscription topics are derived by the authenticated backend from the active membership in the user’s selected current season only, never accepted from the client. Logout removes the device and invalidates its FCM token. Topic subscriptions are kept up to date at registration, but notifications no longer use them. Tokens are redacted in request logs. Subscription operations happen only when membership topics change. Each eligible device has at most two topics: `topic_seasonId_<current_season_id>` and `topic_messId_<current_mess_id>`. The mess topic is reserved for future features and currently sends nothing. Switching season or mess removes old topics on sync.

Delivery is best effort: provider failures are logged without failing notice creation; there is no background retry queue. Android foreground messages display system notifications through the local notifications plugin; iOS uses native foreground presentation. No in-app snackbar is shown. Foreground notifications also preserve notice-detail tap navigation when tapped after the app is closed. Tapping a push opens `/notifications?notification_id=<id>` in the app (older `notice_id` pushes still work), including background and terminated launches; startup checks and login are preserved. The app calls the open endpoint, switches season when needed (showing which mess and season it switched to), then goes to the returned `route`. It follows only routes it lists in `notification_destination.dart`. Web/desktop push is not enabled by this change.

FCM topics are not an authorization boundary: another modified client can subscribe to a predictable topic directly. This implementation excludes tracked ineligible devices, but confidential notice bodies require direct device delivery or an authenticated content fetch instead of topic payloads. See https://firebase.google.com/docs/cloud-messaging/manage-topic-subscriptions.

If registration returns `PERMISSION_DENIED`, grant the service account used by the key the Firebase Cloud Messaging Service Editor role (`roles/cloudmessaging.editor`) on the Firebase project in Google Cloud IAM. Topic management requires `cloudmessaging.topicSubscriptions.create` and `cloudmessaging.topicSubscriptions.delete`; message delivery requires `cloudmessaging.messages.create`. Topics are created automatically when a device subscribes. Provider subscription failures return a sanitized HTTP 503; invalid/unregistered devices return HTTP 400.

IAM role reference: https://docs.cloud.google.com/iam/docs/roles-permissions/firebasecloudmessaging

Flutter notification lifecycle handling lives in `lib/core/helpers/notification_helper.dart` (`NotificationHelper`): payload validation, foreground system display, local/FCM notification taps, background-open events, terminated launch destinations, and listener cleanup. `main.dart` initializes/starts/disposes the helper; `AppRoutes` only defines routes. FCM itself displays notification payloads in the background.
