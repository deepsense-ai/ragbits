# @ragbits/pets

The chat UI of the [`rb2-pets`](https://pypi.org/project/rb2-pets/) extension for Ragbits v2.
Adds the animated pet and its collection panel.

## Who needs this package

Install it only if you embed `ChatWidget` or `ChatPopup` from `@ragbits/chat` in your own React app.
The stock Ragbits chat loads this UI from the `rb2-pets` Python package, so there is nothing to
install from npm.

## Use

Install `rb2-pets` in the Python project that serves the agent, then add the UI to the React app:

```sh
npm install @ragbits/pets @ragbits/chat @ragbits/agui @ragbits/agui-react
```

Register the plugin once, before the widget mounts:

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import pets from '@ragbits/pets'
import '@ragbits/pets/style.css'

registerChatPlugin(pets)

export function SupportChat() {
    return <ChatWidget url="https://helpdesk.example.com/agui" variant="embedded" />
}
```

The components use Tailwind CSS v4 classes. Beside the setup described in the
[embedding guide](https://ragbits.dev/embed.html#extension-plugins), add this package to your stylesheet's
sources, relative to that file:

```css
@source '../node_modules/@ragbits/pets/dist';
```

`petsPlugin({ entry: false })` leaves out the Pets entry, for a host that shows the exported `PetPicker` in its own settings. `addPets` adds the frames of an application's own pets.

## Limits

- The plugin runs only while the server enables the `pets` extension.
- Keep this package and `rb2-pets` on the same version.
- React 18 or 19 is required.

## Documentation

- [The pets extension](https://ragbits.dev/ext-pets.html)
- [Embed the chat](https://ragbits.dev/embed.html)
