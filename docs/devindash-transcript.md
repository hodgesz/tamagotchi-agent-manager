# Synthetic DevinDash chat

**Me:** Preview one squash and pinto bean burrito for delivery. Do not order it.

**Bot:** I'll check the price and show you the cart.

**Bot (cart):** Your delivery cart has one squash and pinto bean Regular Burrito from Demo Taqueria. It costs $17.25 including tax and fees, before tip. With the suggested $2.00 tip, the total is $19.25. No order was placed.

**Me:** Discard the cart without placing an order.

**Bot:** I'll clear the cart.

**Bot (discarded):** I removed the burrito and discarded the cart. No order was placed.

## What the relay checks

The first reply is a status update. The cart or discard result can follow minutes later in a child session.
The summarizer should pick the total including tip. This example lacks a separate `FINAL TOTAL` line,
so the relay must keep confirmation disabled.
