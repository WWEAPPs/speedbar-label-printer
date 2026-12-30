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

## Version 0.9.0 (Dec 2026): label format

Label (40 mm roll; printer "Printable Area" = 34.5 mm and `PRINT_WIDTH_DOTS` = 276; "Top Margin" = 5 mm, the minimum):

1. Size badge in the top left corner: `R` (regular) or `L` (large), white on a black disc, taken from the size word
   in the Square item name; drinks with a single size have none. Then `1/3`, `2/3`... when the same bill has several
   hot drinks; customer name in the middle (ticket name, pickup recipient, or the Square customer's first name;
   blank if none). A name too long for the space left is made smaller, then cut.
2. Short rotating message (`MESSAGES` in `app.py`), then toppings flush right
   (`NOC`, `XCHOC`, `CHOC`, `CIN`, `NOFRO`, `XFRO`). If both do not fit, only the toppings print.
3. Drink instructions, centred, one line with a fixed height capped at about 7 mm (long orders get narrower letters, not smaller ones):
   `½`/`¾` full, `ST`/`W`, milk in a black box (`SOY`, `S` skim, `O` oat, `A` almond, `Z` lactose free;
   Full Cream is not printed), a dash of milk printed small (`M`, `SM`, `SOY M`, `O M`, `A M`, `Z M`, `LEMON`, `WATER`), syrup (`C` caramel, `V` vanilla, `HZ` hazelnut),
   `D` underlined for decaf, drink (`C` cappuccino, `F` flat white, `L` latte, `SB` espresso, `ST SB` double espresso,
   `PL` piccolo, `MAC` macchiato, `LB` long black, `CHAI`, `HC` hot chocolate, `MATCHA`, `MOCHA`, `MASALA`;
   teas `EBT`, `GT`, `PPT`, `CHAMOT`, `EGT`, `LGT`; others print their Square name),
   `!` extra hot, then sugar (number), Equal (`2eq`) or honey (`1H`) small and lowered, the size of WARM.
   The same sweetener picked more than once adds up: `1 Sugar` + `2 Sugars` prints `3`, `1/2 Honey` + `2 Honey` prints `2½H`.
   Sugar, Equal and honey are added separately.
4. Extras and item notes on the left (`HERE`, `BYO`...), `WARM` or `ICED` on the right; 1 mm of paper below.

Rules:
- Only hot drinks get a label: items in `LABEL_CATEGORIES` (default: SB Hot Coffee, SB Hot Drinks, SB Hot Tea).
  If the catalog cannot be read, only known drink names print. Custom amounts print only if their note names a drink.
- Catering never gets a label: items in `NO_LABEL_CATEGORIES` (default: SB Catering) are skipped, even when they are
  also in a hot-drink category. Catering is rung up after the drinks are made.
- A drink with the `HERE` modifier never gets a label (`NO_LABEL_MODIFIERS`, default: HERE): it is drunk in the shop,
  so Square prints a paper docket for it instead (a printer profile routed by that modifier).
- Payments older than `MAX_PAYMENT_AGE_MIN` (default 10) are ignored, so old orders never print after a restart.
- Size (Reg / Large) is not printed.

Tools (need the `ADMIN_KEY` environment variable):
- `/admin/clear?key=...` empties the print queue.
- `/admin/test?key=...` prints one sample label.
- `/admin/recent?key=...&n=8` shows the labels of the last orders (open and completed) without printing them.
- `/preview` shows a sample label (no key needed).
- `/health` also shows whether the printer is online, how many seconds ago it last polled, its status, and when the catalog was loaded.

Speed:
- One reused connection to Square; the Square catalog is loaded into memory at start-up and refreshed every 3 hours,
  so a sale needs a single call to Square (the order). Lookups that are still needed run in parallel.
- Square notifies each payment twice; the second notice is ignored.
- The logs show `SALE ...` (labels queued, ms, seconds after payment) and `PRINTED ...` (seconds after payment).
- Printer polling time: 2 seconds (printer web configuration, CloudPRNT).
- `/health` has a `timing` block: for the last sales, how long Square's notice took after the payment, our own work,
  the wait for the printer and the total, each with median, 90th percentile and worst case.
- Probe (measure only, printing does not use it): the service also asks Square for new payments every `PROBE_POLL_S`
  seconds (default 1; 0 turns it off) to compare with the notice; it stops by itself `PROBE_HOURS` (default 72) after
  the service starts. `timing.asking_would_save` is the time that asking would have saved on each sale.

Fonts (DejaVu, free licence) are included in the repository so the server does not depend on system fonts.
