# Dashboards

A dashboard is a page in the sidebar of Home Assistant. Its configuration has views, the tabs of the dashboard. A view has sections, and a section has cards.

## Workflow

1. List the dashboards with `lovelace__list_dashboards`. Ask the user which dashboard to change if it is not clear. Do not replace a dashboard that the user did not name.
2. Learn the home before you design. Find the areas, devices and entities with `search__search`. Do not guess an entity_id.
3. List the custom cards with `lovelace__list_resources` before you use one.
4. To make a dashboard, use `lovelace__create_dashboard` with the configuration.
5. To change a dashboard, get the configuration with `lovelace__get_config`. Then change parts of it with `lovelace__patch_config` and the `config_hash` that you got. Use `lovelace__save_config` only to replace everything.
6. After a change, tell the user what changed and where. You can't see the dashboard, so ask the user to look at it.

A dashboard with `generated` true has no configuration: Home Assistant generates its content. A configuration that you store replaces the generated content. Tell the user before you do this for the default dashboard `lovelace`.

A dashboard with a `strategy` is generated from a few settings. To change its cards, replace the whole configuration with views. This can't be turned back, so ask the user first.

## The configuration

```json
{
  "views": [
    {
      "title": "Living room",
      "path": "living-room",
      "icon": "mdi:sofa",
      "type": "sections",
      "max_columns": 3,
      "badges": [
        { "type": "entity", "entity": "sensor.living_room_temperature" }
      ],
      "sections": [
        {
          "type": "grid",
          "cards": [
            { "type": "heading", "heading": "Lights", "icon": "mdi:lightbulb" },
            {
              "type": "tile",
              "entity": "light.ceiling",
              "features": [{ "type": "light-brightness" }]
            },
            { "type": "tile", "entity": "light.floor_lamp" }
          ]
        },
        {
          "type": "grid",
          "cards": [
            { "type": "heading", "heading": "Climate" },
            { "type": "thermostat", "entity": "climate.living_room" }
          ]
        }
      ]
    }
  ]
}
```

### Views

- Use `"type": "sections"` for every new view. A view without a type is an old masonry view with `cards` and no sections: keep it as it is unless the user asks to convert it.
- Give each view a `title` and a `path`. The path is the last part of the URL: lowercase letters, digits and hyphens.
- `max_columns` is the number of section columns on a wide screen, 4 by default.
- `badges` show small facts for the whole view, above the sections: the temperature, who is home, an alarm.
- `"subview": true` hides the view from the tabs and gives it a back button. Open it with a `navigate` action. `back_path` sets where the back button goes.
- `"type": "panel"` shows one card on the whole page. Use it for a map or a floor plan.

### Sections

- A section has `"type": "grid"` and `cards`.
- Start each section with a `heading` card. Do not use the `title` of a section, it is deprecated.
- A section is 12 columns wide. `column_span` makes a section as wide as several section columns.
- Keep a section short: one room, one subject or one task.

### Cards

Every card has a `type`. A card in a section can have `grid_options`:

- `columns`: the width, 1 to 12, or `"full"`. Use 12, 6, 4 or 3 so cards line up.
- `rows`: the height in rows, or `"auto"`.
- Do not use `layout_options`, it is deprecated.

| Card type | Use it for | Main keys |
| --- | --- | --- |
| `tile` | One entity. The default choice. | `entity`, `name`, `icon`, `color`, `features`, `state_content`, `vertical` |
| `heading` | The title of a section. | `heading`, `heading_style` (`title` or `subtitle`), `icon`, `badges` |
| `thermostat` | A climate entity with a dial. | `entity`, `features` |
| `picture-entity` | A camera or an image entity. | `entity`, `camera_view` (`auto` or `live`), `show_state`, `show_name` |
| `history-graph` | The recent states of entities. | `entities`, `hours_to_show` |
| `statistics-graph` | Long periods of numeric sensors. | `entities`, `stat_types` (`mean`, `min`, `max`, `sum`, `state`, `change`), `period`, `days_to_show`, `chart_type` |
| `gauge` | One number on a scale. | `entity`, `min`, `max`, `severity` |
| `entities` | A compact list of many entities. | `title`, `entities` |
| `area` | One area with its sensors and controls. | `area` (the area_id), `display_type`, `features` |
| `weather-forecast` | A weather entity. | `entity`, `show_forecast`, `forecast_type` |
| `media-control` | A media player with artwork. | `entity` |
| `map` | Persons and trackers on a map. | `entities`, `hours_to_show` |
| `calendar` | Calendar entities. | `entities`, `initial_view` |
| `todo-list` | A to-do list entity. | `entity` |
| `logbook` | What happened to entities. | `target`, `hours_to_show` |
| `alarm-panel` | An alarm with a keypad. | `entity`, `states` |
| `button` | A large button for one action. | `entity`, `name`, `icon`, `tap_action` |
| `markdown` | Text. The only card that renders templates. | `content`, `title` |
| `iframe` | A web page. | `url`, `aspect_ratio` |

`horizontal-stack`, `vertical-stack` and `grid` put cards in a card. In a sections view you do not need them: use `grid_options`.

A custom card has the type `custom:<name>`, like `custom:mushroom-light-card`. Only use one when its resource is in `lovelace__list_resources`. Prefer the built-in cards.

### Tile features

`features` adds controls to a tile. Each feature is an object with a `type`. Only use a feature that fits the domain of the entity:

- `light`: `light-brightness`, `light-color-temp`, `light-color-favorites`
- `cover`: `cover-open-close`, `cover-position`, `cover-tilt`
- `fan`: `fan-speed`, `fan-preset-modes`, `fan-oscillate`
- `climate`: `target-temperature`, `climate-hvac-modes`, `climate-preset-modes`, `climate-fan-modes`
- `media_player`: `media-player-playback`, `media-player-volume-slider`, `media-player-source`
- `lock`: `lock-commands`. `alarm_control_panel`: `alarm-modes`. `vacuum`: `vacuum-commands`. `lawn_mower`: `lawn-mower-commands`
- `select`, `input_select`: `select-options`. `number`, `input_number`: `numeric-input`. `counter`: `counter-actions`
- `humidifier`: `humidifier-toggle`, `humidifier-modes`, `target-humidity`. `water_heater`: `water-heater-operation-modes`
- `valve`: `valve-open-close`, `valve-position`. `timer`: `timer-actions`. `update`: `update-actions`
- Entities that turn on and off: `toggle`. Numeric sensors: `trend-graph`

Add features to the main controls of a view. Do not add them to every tile, and not to sensors that only show a value.

### Actions

A card reacts to a tap with `tap_action`, and also has `hold_action` and `double_tap_action`. Without them, a tap on a tile opens the details of the entity, or toggles it.

```json
{
  "type": "tile",
  "entity": "script.good_night",
  "tap_action": {
    "action": "perform-action",
    "perform_action": "script.turn_on",
    "target": { "entity_id": "script.good_night" },
    "confirmation": { "text": "Start the night routine?" }
  }
}
```

- `"action"` is one of `more-info`, `toggle`, `perform-action`, `navigate` (with `navigation_path`, like `/energy-view/solar`), `url` (with `url_path`), `assist` and `none`.
- Use `perform-action` with `perform_action`. Do not use `call-service` or `service`, they are deprecated.
- An action can't have a template. To do something that depends on a state, call a script.

### Visibility

Every card, badge and section can have `visibility`, a list of conditions that must all be true:

```json
"visibility": [
  { "condition": "state", "entity": "binary_sensor.washer", "state": "on" },
  { "condition": "screen", "media_query": "(min-width: 768px)" }
]
```

The conditions are `state` (`entity`, `state` or `state_not`), `numeric_state` (`entity`, `above`, `below`), `screen` (`media_query`), `user` (`users`, a list of user IDs), `time` (`after`, `before`, `weekdays`), `and`, `or` and `not` (`conditions`). Note the key `entity`, not `entity_id`. Use `visibility`, not a `conditional` card.

## Design rules

- Make a dashboard for a purpose: a room, a floor, or a task such as energy, security or media. Do not put every entity on it.
- Look at the device of an entity for its other entities, such as the battery of a sensor. Group by area.
- Show the entities that the user controls or reads every day. An entity with the category `diagnostic` or `config` does not belong in the main sections. If such entities matter, such as batteries, put them in a section "Maintenance" at the end.
- Use a `thermostat` card for the main climate entity of a view, and tiles for the others.
- Use a `picture-entity` card for a camera.
- Use `statistics-graph` for long periods and energy, and `history-graph` for the states of the last hours or days.
- Name a tile only when the name of the entity is not clear in its section. Under a heading "Lights", the name "Ceiling" is better than "Living room ceiling light".
- Use the same order of sections on each view: the controls first, then the facts, then maintenance.
- Do not hide information in colors only, and do not use many colors. Set `color` on a tile only when it has a meaning.

## Change a part of a dashboard

`lovelace__patch_config` takes JSON Patch operations. A path is a JSON Pointer to a place in the configuration:

- `/views/0`: the first view
- `/views/0/sections/1/cards/2`: the third card of the second section of the first view
- `/views/0/cards/0`: the first card of a view that has no sections
- `/views/0/badges/-`: the end of the badges, to add one

Examples:

```json
[
  { "op": "add", "path": "/views/0/sections/0/cards/-", "value": { "type": "tile", "entity": "light.desk" } },
  { "op": "replace", "path": "/views/0/sections/1/cards/2/name", "value": "Desk" },
  { "op": "remove", "path": "/views/1/sections/0/cards/3/features" },
  { "op": "move", "from": "/views/0/sections/0/cards/4", "path": "/views/0/sections/1/cards/0" }
]
```

- Get the configuration first, and count the indexes in it. An index starts at 0.
- `add` to an index of a list puts the value before the item at that index. `add` to a key of an object sets the key.
- `replace` needs a value that exists. `remove` on a list item moves the items after it one index down, also for the next operations of the same call.
- To remove several items from one list, remove the highest index first.
- A large configuration comes as an outline. Get one view with the pointer `/views/<index>`, and patch inside it with full paths.
- If the tool says that the configuration changed, somebody edited the dashboard. Get the configuration again and make the operations again from the new indexes.

## Rules

- The `url_path` of a new dashboard needs a hyphen, like `energy-view`. It can't change later.
- A dashboard in the mode `yaml` can't be changed with these tools.
- A deleted dashboard and a replaced configuration can't be restored. Before you replace or delete, get the configuration and keep it in the conversation.
- A wrong card does not fail when it is stored. It shows an error on the dashboard. Use the keys of this guide, and do not invent card types or keys.
- An entity_id that does not exist shows "Entity not found". Check each one.
