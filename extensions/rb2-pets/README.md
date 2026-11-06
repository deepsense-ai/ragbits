# Pets

Install `rb2-pets` to add a pet collection to chat. Rabbit is available to everyone;
whale unlocks after ten successful user turns or an administrator grant. An application adds its
own pets with `extension(pets=[Pet(...)])` and their frames with `addPets(...)`; a pet may unlock
after `active_days` days with a successful turn, or through the application's achievement
(`extension(achievements={"pet": Achievement(hint, words=(...), tools=(...))})`: a whole word in the
person's message or a tool the turn called). The console previews only Ragbits's own pets. Failed,
cancelled, and confirmation-resume turns do not count. Unlocks and the chosen pet
are stored per tenant and person, across devices. An administrator revocation
wins over an achievement until access is returned to automatic or granted again.

The launcher console's Pets page previews every animation of Ragbits's pets and manages individual
collections. Its read and manage permissions are separate. The application resolves
target accounts through its user directory; the browser cannot choose a tenant.

Import `@ragbits-ext/pets/style.css` and the default plugin when composing a chat UI;
`petsPlugin({ entry: false })` leaves out the Pets workspace entry for a host that shows
`PetPicker` in its own settings.
Custom surfaces use the exported moments, `TourPet`, and schedule/MCP helpers.
`PetPreview` and `PET_ANIMATIONS` are the same components used by the console.
A new character supplies every frame and driver pose in the frontend catalog and
an unlock rule in `catalog.py`; it reuses the complete animation repertoire.

Hosts migrating an existing visibility setting may pass an async
`legacy_visibility(database, principal)` callback to `extension()`. It is imported
once; all subsequent pet preferences belong to this extension.
