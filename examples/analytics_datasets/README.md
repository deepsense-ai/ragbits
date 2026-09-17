# Analytics datasets — two applications, one console build

Two small applications configure the analytics feature differently. The launcher console's
Analytics page renders both without code changes.

| File | Domain | Configuration |
| --- | --- | --- |
| [`support_desk.py`](support_desk.py) | support conversations: channel, queue, CSAT, handling time | `analytics(datasets=[SUPPORT])`: native conversation analytics **on**, an `async` provider, and a conversation link through `conversation_tenant`/`conversation_id` roles |
| [`shop_orders.py`](shop_orders.py) | orders: region, category, money, refunds | `analytics(datasets=[ORDERS], native=False)`: dataset only, a synchronous provider, and an application access-rule seam |

Each file is only a descriptor plus a provider. There is no launcher, console or frontend code.
See [Application analytics datasets](../../docs/how-to/analytics/show_your_own_datasets.md).

## Run under a launcher

The dataset routes answer only a launcher-signed call, and a launcher home serves one
project. Give each example its own home:

```bash
cargo build -p ragbits
mkdir -p /tmp/ragbits-shop && printf '[server]\nport = 8710\n' > /tmp/ragbits-shop/config.toml
RAGBITS_HOME=/tmp/ragbits-shop ./target/debug/ragbits add --name shop --autostart \
  --set path="$PWD/examples/analytics_datasets" --set framework=pydantic_ai \
  --set 'command=["uv","run","shop_orders.py"]' --set uds=false --set port=8711
RAGBITS_HOME=/tmp/ragbits-shop ./target/debug/ragbits up
```

Open `http://127.0.0.1:8710/ragbits/admin/analytics`. Repeat with `support_desk.py`, another home and
other ports.

## Contract fixtures

`fixtures/*.json` contain what each application serves: its public feature announcement,
authenticated discovery and one truncated read. `uv run python examples/analytics_datasets/fixtures.py`
regenerates them. `tests/test_analytics_datasets.py` fails when they are stale.
`launcher/console/src/analytics/datasets.test.ts` runs both through the page's source code.
