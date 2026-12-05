# Scripts

A script is a named sequence of actions that runs when something starts it: the user, an automation, a dashboard, a voice assistant or another script. A script has no trigger of its own.

## Script, scene or automation

- Use a scene to put entities in a fixed state.
- Use a script for steps with an order, a delay, a condition or input.
- Use an automation when the steps must start by themselves, on a trigger. Put steps that several automations share in a script.

## Workflow

1. Find the entities, areas and devices with `search__search`. Do not guess an ID.
2. Find each action and its fields with `homeassistant__search_actions`. Do not guess a field.
3. If you are not sure about an action, try it once with `homeassistant__call_action`.
4. Look at the scripts that exist with `script__list_scripts`, so you do not make a script twice.
5. Create the script with `script__create_script`. If it returns errors, correct all of them and try again.
6. Run the script, see "Run a script". Tell the user what a test run will do before you do it.
7. If a run does not do what it must, read it with `trace__list_traces` and `trace__get_trace`.

To change a script, get its configuration with `script__get_config`, change it, and give the complete configuration to `script__update_script`. A key that you leave out is removed.

## The configuration

```json
{
  "alias": "Good night",
  "description": "Turns off the lights downstairs and locks the front door.",
  "icon": "mdi:weather-night",
  "mode": "single",
  "fields": {
    "brightness": {
      "name": "Brightness",
      "description": "Brightness of the bedroom light, in percent.",
      "selector": { "number": { "min": 1, "max": 100 } }
    }
  },
  "sequence": [
    { "action": "light.turn_off", "target": { "floor_id": "downstairs" } },
    { "action": "lock.lock", "target": { "entity_id": "lock.front_door" } },
    {
      "action": "light.turn_on",
      "target": { "area_id": "bedroom" },
      "data": { "brightness_pct": "{{ brightness | default(10) }}" }
    }
  ]
}
```

- `alias`: the name. Always set it.
- `description`: what the script does. Voice assistants use it to decide when to run the script, so write it for them.
- `mode`: what happens when the script is started while it runs.
  - `single` (default): the new run is refused.
  - `restart`: the run stops and a new run starts. Use it for "turn on, wait, turn off".
  - `queued`: the new run waits. `max` sets the number of runs that can wait.
  - `parallel`: the runs go together. `max` sets the number of runs.
- `fields`: the input of the script. Each field has a `name`, a `description`, and optionally `required`, `example` and a `selector`. A field is a variable in the templates of the sequence. A field that the caller leaves out is not defined, so give it a value in the template: `{{ brightness | default(10) }}`.
- `variables`: variables for the whole sequence. They are set in order, so a variable can use the ones above it.
- `sequence`: the list of steps.

To make a script from a blueprint, give `alias` and `use_blueprint` with the `path` and the `input` of the blueprint, and no `sequence`. Find script blueprints with `blueprint__list_blueprints`.

## Steps

Every step can have an `alias` that says what it does. Add `"continue_on_error": true` to a step that may fail without stopping the script.

Call an action:

```json
{
  "action": "notify.send_message",
  "target": { "entity_id": "notify.phone" },
  "data": { "message": "The washer is done." }
}
```

- `target` has `entity_id`, `device_id`, `area_id`, `floor_id` or `label_id`. Each is one ID or a list.
- `data` has the fields of the action.
- `response_variable` stores what the action returns in a variable.

Wait:

```json
{ "delay": { "minutes": 5 } }
```

```json
{
  "wait_for_trigger": [
    { "trigger": "state", "entity_id": "binary_sensor.door", "to": "off" }
  ],
  "timeout": { "minutes": 10 },
  "continue_on_timeout": false
}
```

- `wait_for_trigger` waits for a change. If the door is closed when the step starts, it waits until the door closes again.
- `{ "wait_template": "{{ is_state('binary_sensor.door', 'off') }}" }` continues at once if the template is true when the step starts.
- Always set a `timeout` on a wait. Without `"continue_on_timeout": false`, the script continues after the timeout. Then `wait.completed` tells if the wait ended before the timeout.

Stop unless a condition is true:

```json
{ "condition": "state", "entity_id": "person.anna", "state": "home" }
```

Choose what to do:

```json
{
  "if": [{ "condition": "numeric_state", "entity_id": "sensor.lux", "below": 50 }],
  "then": [{ "action": "light.turn_on", "target": { "area_id": "hall" } }],
  "else": [{ "action": "light.turn_off", "target": { "area_id": "hall" } }]
}
```

```json
{
  "choose": [
    {
      "conditions": [{ "condition": "time", "after": "22:00:00", "before": "06:00:00" }],
      "sequence": [{ "action": "scene.turn_on", "target": { "entity_id": "scene.night" } }]
    }
  ],
  "default": [{ "action": "scene.turn_on", "target": { "entity_id": "scene.day" } }]
}
```

Repeat. Give `count`, `for_each`, `while` or `until`, and a `sequence`:

```json
{
  "repeat": {
    "for_each": ["light.left", "light.right"],
    "sequence": [
      { "action": "light.toggle", "target": { "entity_id": "{{ repeat.item }}" } },
      { "delay": { "seconds": 1 } }
    ]
  }
}
```

Other steps:

- `{ "variables": { "level": "{{ states('sensor.lux') | float(0) }}" } }` sets variables for the steps after it.
- `{ "parallel": [ ... ] }` runs its steps at the same time. `{ "sequence": [ ... ] }` groups steps.
- `{ "stop": "The door is open.", "error": true }` ends the script with an error.
- `{ "stop": "Done", "response_variable": "result" }` ends the script and returns the variable `result` to the caller.
- `{ "event": "my_event", "event_data": { "key": "value" } }` fires an event.

## Conditions

| Condition | Keys |
| --- | --- |
| `state` | `entity_id`, `state` (one state or a list), optional `attribute`, `for` |
| `numeric_state` | `entity_id`, `above`, `below`, optional `attribute` |
| `time` | `after`, `before`, `weekday` (a list of `mon` to `sun`) |
| `sun` | `after`, `before` (`sunrise` or `sunset`), optional `after_offset`, `before_offset` |
| `zone` | `entity_id`, `zone` |
| `template` | `value_template` |
| `and`, `or`, `not` | `conditions` |

## Rules

- Use `action`, not `service`. Use `target`, not an `entity_id` in `data`.
- Use `entity_id`, `area_id`, `floor_id` or `label_id` in a target. Do not use `device_id` when an entity can do the same: a device ID changes when the device is added again.
- Prefer a `state`, `numeric_state`, `time` or `sun` condition to a `template` condition. A wrong template is false without an error.
- A template is a string in `data`, `target`, `variables`, a delay or a timeout. Do not put a template in the name of a key.
- A state is a string. Convert it before you calculate: `{{ states('sensor.temperature') | float(0) }}`.
- Test a template with `homeassistant__render_template` before you use it.
- Do not use a long `delay` for something that must happen hours later. A delay does not continue after a restart of Home Assistant. Use an automation with a time trigger.
- Do not turn on a scene and then set the same entities again. Put the states in the scene.

## Run a script

Use `homeassistant__call_action`.

- Action `script.<script_id>`, with the fields as data: waits until the script ends, and returns the response of the script.
- Action `script.turn_on` with the target entity_id of the script, and the fields in the data `variables`: starts the script and does not wait.
- Action `script.turn_off` with the target entity_id: stops the runs of the script.

The `script_id` is the ID that the script was created with. It stays the same when the entity_id is changed.
