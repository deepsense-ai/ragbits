# rb2-theme-forest

A deep-green theme for the ragbits chat and the admin console — and the reference for writing a
theme distribution. See [Themes](https://ragbits.dev/themes.html).

```python
import rb2
from rb2.web import WebChannel

app = (
    rb2.create_app()
    .add_theme("forest")
    .add_channel(WebChannel().set_themes(["forest", "forest-dark", "forest-system", "deepsense"], default="forest"))
)
```

The console wears `forest` for this project too: it follows the web channel's default theme unless
the application names another with `app.set_console_theme(...)`.
