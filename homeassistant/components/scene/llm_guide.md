# Scenes

A scene stores a state for each entity in it. When the scene is activated, Home Assistant puts each entity in its stored state.

## Scene or script

- Use a scene for a fixed result, such as "movie night": these lights at these levels, the cover closed.
- Use a script when the steps have an order, a delay or a condition, or when a step is not a state, such as a notification.
- A scene can't toggle and can't change a value relative to the current value.

## Workflow

1. Find the entities with `search__search`. Do not guess an entity_id.
2. Create the scene with `scene__create_scene`.
   - To store the states that entities have now, give `snapshot_entities`. Use this when the user says "save this as a scene".
   - To store other states, give `entities`.
   - You can give both. An entity in both gets the state that it has now.
3. Activate the scene with `homeassistant__call_action`: action `scene.turn_on` with the target entity_id of the scene. The optional data `transition` is the number of seconds that lights take to change.
4. To change a scene, get it with `scene__get_config`, then use `scene__update_scene`.

## The entities

`entities` maps each entity_id to a state, or to an object with the state and attributes:

```json
{
  "light.ceiling": "off",
  "light.floor_lamp": { "state": "on", "brightness": 80, "color_temp_kelvin": 2700 },
  "cover.blinds": { "state": "open", "current_position": 30 },
  "climate.living_room": { "state": "heat", "temperature": 20.5 },
  "media_player.tv": { "state": "on", "source": "HDMI 1" },
  "input_boolean.guest_mode": "on"
}
```

- The state is a string. Use the states that the entity has, such as `on`, `off`, `open`, `closed`, `locked`, `heat`.
- The attributes are the state attributes of the entity, not the fields of an action. Look at the current attributes of the entity with `homeassistant__render_template` if you are not sure: `{{ states.light.floor_lamp.attributes }}`.
- A scene only sets what it lists. An attribute that is not listed keeps its value.
- Give a light that is `on` its brightness, or it turns on at its last level.

Common attributes:

| Domain | State | Attributes |
| --- | --- | --- |
| `light` | `on`, `off` | `brightness` (1-255), `color_temp_kelvin`, `rgb_color`, `hs_color`, `effect` |
| `cover` | `open`, `closed` | `current_position` (0-100), `current_tilt_position` |
| `climate` | the HVAC mode | `temperature`, `target_temp_high`, `target_temp_low`, `preset_mode`, `fan_mode` |
| `fan` | `on`, `off` | `percentage`, `preset_mode`, `oscillating`, `direction` |
| `media_player` | `on`, `off`, `playing`, `paused` | `volume_level` (0-1), `is_volume_muted`, `source`, `sound_mode` |
| `switch`, `input_boolean`, `automation` | `on`, `off` | |
| `lock` | `locked`, `unlocked` | |
| `input_number`, `number` | the value | |
| `input_select`, `select` | the option | |

A scene can also hold `alarm_control_panel`, `counter`, `group`, `humidifier`, `input_datetime`, `input_text`, `remote`, `text`, `timer`, `vacuum` and `water_heater` entities. Entities of other domains, such as `sensor` and `binary_sensor`, are ignored: they have no state to set.

## Rules

- Give a light only one color attribute.
- A snapshot stores all attributes of the entity. This is correct, the attributes that can't be set are ignored.
- Only scenes made in Home Assistant can be changed. A scene from an integration, such as a Philips Hue scene, is changed in the app of that integration.
- The `entities` of `scene__update_scene` replace all entities of the scene. To add or refresh one entity, give it in `snapshot_entities` and leave out `entities`.
- After a rename of an entity, the scene still holds the old entity_id. Update the scene.

## Temporary scenes

To store states and restore them later in a script, do not create a scene with these tools. Use the action `scene.create` with `scene_id` and `snapshot_entities`, and later `scene.turn_on` on `scene.<scene_id>`. Such a scene is not stored and is gone after a restart.
