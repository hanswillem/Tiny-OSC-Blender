# Tiny OSC Blender

A small Blender add-on for receiving OSC messages and mapping them to Blender properties. Designed with TouchDesigner in mind, but probably, maybe, compatible with Pure Data, Max/MSP and other OSC-capable tools.

## Installation & Setup
1. Download **tiny_osc.py**, and install through Blender's preferences.
2. Find it in the **N-Panel** of the viewport.
3. Under **OSC input**, set the UDP port (default **10000**) and press **Listen**.

Tiny OSC listens on **localhost (127.0.0.1)** only. Run your OSC sender on the same computer and send to this address and port.

The **OSC input** heading shows whether the listener is off, waiting for OSC, receiving OSC, or idle. It also reports port errors. The add-on applies incoming OSC values continuously at ~60 Hz. Each expanded mapping shows its latest received value in parentheses after its address.

## Making Mappings
- Under **Mappings:**, click the **+** button to add a new mapping. New mappings appear below it.
- Enter the **OSC Address**. In TouchDesigner this is the channel name being sent over OSC.
- Click the eyedropper next to **Blender Full Data Path**, then click a numeric property in Blender to capture its path. Pick an individual component for vector properties, such as Location X. Press **Esc** or right-click to cancel.
- Alternatively, right-click a property, choose **Copy Full Data Path**, and paste it into the field.

- Click **+** at the end of the first data path row to add another target for the same OSC address. Click **×** on an extra row to remove it. To drive multiple vector components, give each component its own path.
- Click the arrow to the left of a data path to show or hide its **Scale** and **Offset** controls. They start collapsed, and their values still apply when hidden. Tiny OSC applies `input × scale + offset` to that target. Scale defaults to `1` and Offset to `0`. Use a negative scale to invert the signal.

You can target most Blender properties. Just try it.

## Baking Keyframes
- With **Listen** enabled and at least one mapping configured, place the playhead anywhere in the timeline and click **Bake Keyframes** under **Record:**, below the mappings. Blender will start playback and insert keys as OSC values arrive.

The resulting animation curves can look a bit wonky, but wonky is good.
