# Speed Bar — Square → Star TSP100IVSK label engine

This is the first working scaffold for the custom label path we designed.

## What it does

1. Receives `payment.created` / `payment.updated` from Square.
2. Ignores everything until the payment is `COMPLETED`.
3. Reads the `order_id`.
4. Retrieves the full Square order.
5. Uses the Square order `ticket_name` as the customer name when available.
6. Reads each line item and its modifiers.
7. Identifies the milk modifier by its Square **Modifier List ID**.
8. Renders a 40 mm monochrome PNG:
   - customer name on the first line;
   - item/code + all modifiers concatenated;
   - milk modifier in white text on black;
   - largest font that fits;
   - wraps only when needed;
   - no logical margins.
9. Queues the PNG.
10. Serves it to the Star TSP100IVSK through CloudPRNT.
11. Prevents duplicate prints using Square `event_id` and order/line/unit uniqueness.

## Important before production

The physical Star printer setting still controls the real 40 mm printing width and cutter/top-margin behaviour.
`PRINT_WIDTH_DOTS` and `MIN_LABEL_HEIGHT_DOTS` are intentionally configurable until we print a calibration sample on your exact printer.

## Local test

```bash
python -m venv .venv
# activate the environment
pip install -r requirements.txt
cp .env.example .env
uvicorn app:app --host 0.0.0.0 --port 8000
```

Open:

`http://localhost:8000/preview?name=JAMIE&code=LCAC2eq&milk_start=2&milk_len=1`

This generates the label renderer without requiring Square or the printer.

## Square setup

Create a Square Developer application and use production credentials only when ready.

Required permissions:
- `PAYMENTS_READ`
- `ORDERS_READ`
- `ITEMS_READ`

Webhook event types:
- `payment.created`
- `payment.updated`

Notification URL:
- `https://YOUR-PUBLIC-DOMAIN/square/webhook`

Copy the webhook Signature Key into:
- `SQUARE_WEBHOOK_SIGNATURE_KEY`

Set the **exact same public notification URL** in:
- `SQUARE_WEBHOOK_URL`

Set your production token in:
- `SQUARE_ACCESS_TOKEN`

Strongly recommended:
- set `SQUARE_LOCATION_ID` to the Speed Bar location, so Jamdrop or any other location cannot trigger this printer.

## Milk highlighting

Set:
- `MILK_MODIFIER_LIST_ID=<Square ID of the milk modifier list>`

The program looks up the selected modifier's Catalog object and reads its `modifier_list_id`. This means the black highlight remains correct even if you later change `A` to another code.

## Star CloudPRNT

Configure the printer CloudPRNT URL to:

`https://YOUR-PUBLIC-DOMAIN/cloudprnt`

The printer polls this URL. If a job is ready, the service advertises `image/png`, the printer GETs the PNG, prints it, then confirms with DELETE.

Optionally set:
- `STAR_PRINTER_MAC`

to prevent another Star printer from pulling Speed Bar jobs.

## Next calibration

We will calibrate these values on the real printer:
- `PRINT_WIDTH_DOTS`
- `MIN_LABEL_HEIGHT_DOTS`
- `NAME_MAX_FONT_PX`
- `CODE_MAX_FONT_PX`
- `MIN_CODE_FONT_PX`

Do not tune them by guessing. Print a calibration sample first.

## Version 0.7.0 (Dec 2026): new label format

Label (40 mm roll, printer "Printable Area" = 32 mm, "Top Margin" = 5 mm, which is the minimum):

1. Customer name (ticket name, pickup recipient, or the Square customer's first name). Blank if none.
2. Short rotating message (`MESSAGES` in `app.py`).
3. Drink instructions on one line with a fixed height; long orders get narrower letters, not smaller ones.
   Order: `½`/`¾` full, `ST`/`W`, milk in a black box (Full Cream is not printed, except as `FC` when it is a dash of milk),
   syrup (`C` caramel, `V` vanilla, `H` hazelnut), `D` underlined for decaf, drink
   (`C` cappuccino, `F` flat white, `L` latte, `SB` espresso, `PL` piccolo, `LB` long black, `CHAI`, `MATCHA`, `MOCHA`, `MASALA`;
   any other drink prints its Square name), `!` extra hot, sugar (number) or Equal (`2eq`) smaller and lowered.
   Lactose free prints a circled Z.
4. Extras and item notes on the left (toppings, `HERE`, `BYO`), `WARM` or `ICED` on the right.

Rules:
- Only hot drinks get a label: items in `LABEL_CATEGORIES` (default: SB Hot Coffee, SB Hot Drinks, SB Hot Tea).
  Food and cold drinks (iced, smoothies, milkshakes) do not. If the catalog cannot be read, only known coffee names print.
- Orders with several drinks print `1/3`, `2/3`, `3/3` top left (same bill only).
- A custom amount prints its note; with no note it prints nothing.
- Payments older than `MAX_PAYMENT_AGE_MIN` (default 10) are ignored, so old orders never print after a restart.

Tools (need the `ADMIN_KEY` environment variable):
- `/admin/clear?key=...` empties the print queue.
- `/admin/test?key=...` prints one sample label.
- `/admin/recent?key=...&n=8` shows the labels of the last orders without printing them.
- `/preview` shows a sample label (no key needed).

Fonts (DejaVu, free licence) are included in the repository so the server does not depend on system fonts.
