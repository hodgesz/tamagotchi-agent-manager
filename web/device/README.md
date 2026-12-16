Lab copy of the busy-beaver repo's web/ client (index.html, app.js, style.css), served at /device.
The changes: an agent logo in the screen's corner while a card is up, from `agent_card` messages, and the voice-task
card from `card` messages (title, detail, task or question, a hold bar that arms only after the readback was played,
and Cancel; a 1.5 s hold sends `confirm_hold` with the card's id).
Pickup or delivery (Dec 9): the cart shows the lab's `fulfillment` with its place (`pickup_from`, or the `address`
label) under the store, "Ready in" for a pickup, and Order reads "Hold to order pickup" or "Hold to order delivery". It
arms only on a cart that names both; picking a past order stays voice-only here ("option one for pickup").
The real firmware ignores message types it does not know, so the device is not affected.
