# Google Cloud setup for Gmail push

Use this guide with hermes-gmail 2.2.0 or later. First complete the [mailbox setup](../README.md#set-up)
and confirm that `hermes gmail check` can read the mailbox. Keep that Gmail OAuth sign-in.
It reads mail, sends replies and asks Gmail to renew notifications.

**Already using Pub/Sub?** Keep the existing topic and subscription. Check their names and the publisher below,
then [create the subscriber](#2-create-the-subscriber). You can switch the receiver without moving the mailbox or its history.

| Who | What it does | Where to grant access |
| --- | --- | --- |
| Google's `gmail-api-push@system.gserviceaccount.com` | Publishes a notification when the mailbox changes | **Pub/Sub Publisher** on the topic |
| Your dedicated service account | Receives and acknowledges notifications | **Pub/Sub Subscriber** on the subscription |
| The same service account | Checks that the subscription belongs to the expected topic | **Pub/Sub Viewer** on the subscription, recommended |

The notification wakes the plugin. It then asks Gmail for changes. The service account needs no mailbox access,
Workspace domain-wide delegation or project-wide roles.

## 1. Connect Gmail to a topic

1. In the [Google Cloud console](https://console.cloud.google.com/), select the project that owns the
   [OAuth client](https://console.cloud.google.com/auth/clients) you used for Gmail. Copy its **project ID**.
   [Gmail checks the project ID](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users/watch)
   in the topic name. The display name and project number are different values.
2. Enable the [Pub/Sub API](https://console.cloud.google.com/apis/library/pubsub.googleapis.com).
   Open [Topics](https://console.cloud.google.com/cloudpubsub/topic/list), choose **Create topic**, enter
   `gmail-events`, clear **Add a default subscription**, and create the topic.
3. Select the topic. Open **Show info panel → Permissions → Add principal**.
   Enter `gmail-api-push@system.gserviceaccount.com`, choose **Pub/Sub Publisher**, and save.
   Check that the binding appears on this topic. This is [Google's Gmail publisher](https://developers.google.com/workspace/gmail/api/guides/push).
4. Open [Subscriptions](https://console.cloud.google.com/cloudpubsub/subscription/list) and choose **Create subscription**.
   Enter `hermes-gmail`, select the topic above, choose **Pull** and select **Never expire** under expiration.
   Create it and confirm its topic. Give each mailbox its own subscription.

Choose **Pull** even though the plugin calls this feature push. Gmail publishes the event immediately.
Hermes waits for it over an outbound connection. You do not need a public URL or a webhook.

## 2. Create the subscriber

1. In [IAM & Admin → Service Accounts](https://console.cloud.google.com/iam-admin/serviceaccounts),
   choose **Create service account**. Use an ID such as `hermes-gmail-reader`. Finish with **Done**,
   leaving the optional project roles and user access blank. Copy the new service account's email address.
2. Return to **Pub/Sub → Subscriptions** and select `hermes-gmail`. Check that you have the subscription open.
   In **Show info panel → Permissions → Add principal**, paste the new service account email.
3. Select **Pub/Sub Subscriber**. Add **Pub/Sub Viewer** on this same subscription if you want the topic check.
   Save and confirm the account appears under the selected roles. Leave existing bindings in place.
   [Google lists the permissions for each role](https://docs.cloud.google.com/pubsub/docs/access-control).
4. Under **Service Accounts**, open the account you just created. Choose **Keys → Add key → Create new key → JSON → Create**.
   Google [downloads the private key once](https://docs.cloud.google.com/iam/docs/keys-create-delete).
   Protect it immediately. Keep it out of source control, shell history, chat and logs.

If your organization blocks key creation, use [user OAuth for Pub/Sub](../README.md#user-oauth-default)
or keep polling. If policy blocks Gmail's publisher, check the [domain sharing restriction](https://developers.google.com/workspace/gmail/api/guides/push)
with your Cloud administrator. Neither problem requires changing the Workspace session length.

## 3. Configure the mailbox profile

Use the profile that owns the **mailbox**, even if the gateway starts in a different profile.
For a named profile, use its own `.env` and `config.yaml` and run the commands below with
`hermes -p PROFILE gmail …`. Use the gateway's starting profile for the restart.

1. Follow the [key and fingerprint instructions](../README.md#service-account-optional-since-220).
   Store the compact, single-line JSON in `GMAIL_PUBSUB_SERVICE_ACCOUNT_JSON` in the mailbox profile's
   protected `.env`. Only its SHA-256 fingerprint goes into `config.yaml`.
2. Merge these fields into the existing `platforms.gmail.extra` block. Keep the mailbox address,
   sender rules and any existing polling interval. Replace each example name with the resource name from Google.

   ```yaml
   watch_topic: projects/example-project/topics/gmail-events
   subscription: projects/example-project/subscriptions/hermes-gmail
   pubsub_auth: service_account
   pubsub_key_sha256: "<64 lowercase hex digits>"
   poll_interval_seconds: 60
   ```

3. Restart the gateway with `hermes gateway restart`. Wait for the first sync so the gateway can create the Gmail watch.
   Run `hermes gmail check`. It checks the subscriber's permissions without taking a notification.
   In this mode, skip `hermes auth add gmail-platform:pubsub`.
   [Remove unneeded download copies](https://docs.cloud.google.com/iam/docs/best-practices-for-managing-service-account-keys)
   once the key is stored securely.

## 4. Verify delivery

In the mailbox profile, let the receiver connect. Record `last_push` before the test.

```sh
hermes gmail status --json
hermes gmail renew
hermes gmail status --json
```

Each field answers a different question.

| Field | What it tells you |
| --- | --- |
| `pubsub_auth: service_account` | The mailbox is configured to use the service account. |
| `push_stream: streaming` | The receiver matched the topic and made a successful pull. That pull can be empty. |
| `watch_expires` | Gmail accepted the watch. A later expiry confirms renewal. |
| `last_push` | A newer timestamp means the receiver got at least one notification and attempted to acknowledge it. |
| `last_sync` | The plugin checked Gmail. A scheduled poll also updates this time. |

[Google describes an immediate notification after a successful watch call](https://developers.google.com/workspace/gmail/api/guides/push).
In live testing, a **fresh watch** produced a notification and a sync within one second.
Three renewals of an **existing watch** extended the expiry without a new `last_push`.
If that happens, leave the watch running and test the receiver separately before changing permissions.

### Test the receiver without sending mail

1. Confirm the topic is dedicated to this mailbox. A published message goes to every subscription on the topic.
2. Use an operator account that already has permission to publish. Keep the receiver's permissions unchanged.
3. In [Pub/Sub → Topics](https://console.cloud.google.com/cloudpubsub/topic/list), open the watched topic.
   Under **Messages**, select [Publish message](https://docs.cloud.google.com/pubsub/docs/publisher).
   Enter `notification-test` in **Message body** or add a test attribute, then publish once.
   Leave the subscription's pull controls alone.
4. After a few seconds, run `hermes gmail status --json` again. Look for a newer `last_push` followed by a sync.
   The plugin ignores the test payload and checks Gmail for actual changes. Normal inbox rules still apply.

Repeat the receiver test after an hour to check that it still works after the original signed credential expires.

### Check the full path from Gmail

Compare `last_push` before and after a new message reaches the watched inbox, with no manual publication
during the test. A sender outside the allowlist can trigger a notification without getting a reply.
If the direct test worked but a new inbox message produces no push, check the Gmail publisher permission,
the watched project and the topic. Keep polling enabled while troubleshooting.

For an integration test in a dedicated mailbox, a fresh registration can also confirm Gmail publication without
an email. In our test we used the Gmail API's [users.stop](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users/stop)
for that mailbox and app, then immediately ran `hermes gmail renew` in the mailbox profile.
Stopping a watch interrupts push until registration succeeds. Reserve this for a controlled test with polling
active and a working Gmail sign-in. Verify the new expiry, `last_push` and `last_sync`.

## 5. Troubleshooting and rotation

| What you see | What to check |
| --- | --- |
| `missing_key`, `missing_pin` or `wrong_key` | Check the mailbox profile. Recompute the digest over the exact JSON without the surrounding quotes or a trailing newline. Restart after changing it. |
| `key_rejected` | Check the machine clock and whether the key ID still belongs to an active key on this service account. |
| `no_consume` or `permission_denied` | Check the subscription ID, the account email and its Subscriber role on that subscription. |
| `streaming_unchecked` | The receiver can pull. Add Viewer on this subscription to let it verify the topic. |
| `wrong_topic` | Compare the subscription's topic in Google Cloud with `watch_topic`. The receiver stops before taking any messages. |
| Renewal fails | Check the Gmail OAuth sign-in, the topic's project ID and the Gmail publisher binding. |
| Renewal succeeds but `last_push` stays old | Confirm the subscription belongs to the watched topic and no second receiver is taking its messages. |

To rotate the key, install a replacement and its matching fingerprint together. Restart and repeat the delivery test
before [retiring the old key](https://docs.cloud.google.com/iam/docs/key-rotation).
To return to polling, remove `watch_topic`, `subscription`, `pubsub_auth` and `pubsub_key_sha256` together,
keep the desired polling interval, and restart. Keep the Gmail sign-in.
