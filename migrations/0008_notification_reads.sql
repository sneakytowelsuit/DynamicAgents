-- 0008_notification_reads.sql: per-viewer read state. A notification may now be addressed to a
-- role ('role:admin', see hollow.core.rbac.recipients_of); whether it is read is a per-viewer
-- fact, so read state moves out of the notification row into (notification_id, subject).
-- `notifications.read_at` is kept for history but no longer written or read. Forward-only.

CREATE TABLE notification_reads (
    notification_id text NOT NULL REFERENCES notifications (id) ON DELETE CASCADE,
    subject         text NOT NULL,
    read_at         double precision NOT NULL,
    PRIMARY KEY (notification_id, subject)
);

INSERT INTO notification_reads (notification_id, subject, read_at)
SELECT id, recipient, read_at FROM notifications WHERE read_at IS NOT NULL;
