"""Build the opt-in Corpse recovery data pack for Minecraft 1.21.1.

Only native NBT copies touch item data: converting mod components to SNBT is
lossy (some legal saved components have keys the command parser rejects).
Player selection is a world scoreboard setting, never part of this source.
"""
import argparse
import json
from pathlib import Path

NS = 'aethernum_recovery'
OBJ = 'aeth_recovery'
AUTO = 'aeth_auto'
DEATHS = 'aeth_deaths'
WAIT = 'aeth_wait'
TX = f'{NS}:journal current'
LISTS = ('MainInventory', 'ArmorInventory', 'OffHandInventory', 'Items')
COLORS = ('', 'white_', 'orange_', 'magenta_', 'light_blue_', 'yellow_',
          'lime_', 'pink_', 'gray_', 'light_gray_', 'cyan_', 'purple_',
          'blue_', 'brown_', 'green_', 'red_', 'black_')
HELD = '@e[type=minecraft:item,tag=aeth_recovery_hold]'
CURRENT = '@e[type=minecraft:item,tag=aeth_recovery_new,limit=1]'
OWNED = '@e[type=corpse:corpse,nbt={Death:{PlayerUuid:$(owner)}}]'
ALIVE = '@a[scores={aeth_auto=1..},nbt={UUID:$(owner)},nbt=!{Health:0.0f}]'


def functions():
    f = {}
    def put(name, *lines):
        f[name] = list(lines)
    def call(name):
        return f'function {NS}:{name}'
    def score(name, value):
        return f'scoreboard players set #{name} {OBJ} {value}'
    def offset(axis, delta):
        action = 'add' if delta >= 0 else 'remove'
        return f'scoreboard players {action} #{axis} {OBJ} {abs(delta)}'
    def data(path, value):
        return f'data modify storage {TX}.{path} set value {value}'

    put('load',
        f'scoreboard objectives add {AUTO} dummy',
        f'scoreboard objectives add {DEATHS} deathCount',
        f'scoreboard objectives add {WAIT} dummy',
        f'scoreboard objectives add {OBJ} dummy',
        f'scoreboard players add #busy {OBJ} 0',
        f'scoreboard players add #serial {OBJ} 0',
        # Loading can be restarted; a partially executed item transfer cannot.
        f'execute if score #busy {OBJ} matches 1 run {call("cleanup")} with storage {TX}.args',
        f'execute if score #busy {OBJ} matches 1 run {score("busy", 0)}',
        f'execute if score #busy {OBJ} matches 2 run {score("busy", 3)}')
    put('tick',
        f'scoreboard players add @a[scores={{{AUTO}=1..}}] {WAIT} 0',
        f'scoreboard players remove @a[scores={{{WAIT}=1..}}] {WAIT} 1',
        f'execute if score #busy {OBJ} matches 2 run {call("fault")}',
        f'execute if score #busy {OBJ} matches 1 run scoreboard players remove #delay {OBJ} 1',
        f'execute if score #busy {OBJ} matches 1 if score #delay {OBJ} matches ..0 run {call("dispatch")} with storage {TX}.args',
        f'execute if score #busy {OBJ} matches 0 as @a[scores={{{AUTO}=1..,{DEATHS}=1..,{WAIT}=..0}},nbt=!{{Health:0.0f}}] at @s if score #busy {OBJ} matches 0 run {call("begin")}')
    put('begin',
        # Missing LastDeathLocation never discards the pending death count.
        'execute unless data entity @s LastDeathLocation run return 0',
        f'data modify storage {NS}:journal previous set from storage {TX}',
        f'data modify storage {TX} set value {{status:"loading",args:{{}},items:[],corpses:[],boxes:[]}}',
        f'data modify storage {TX}.args.owner set from entity @s UUID',
        f'data modify storage {TX}.args.dimension set from entity @s LastDeathLocation.dimension',
        f'data modify storage {TX}.args.x set from entity @s LastDeathLocation.pos[0]',
        f'data modify storage {TX}.args.z set from entity @s LastDeathLocation.pos[2]',
        f'scoreboard players operation #observed {OBJ} = @s {DEATHS}',
        f'scoreboard players add #serial {OBJ} 1',
        f'execute store result storage {TX}.serial int 1 run scoreboard players get #serial {OBJ}',
        score('busy', 1), score('delay', 20),
        f'{call("load_chunks")} with storage {TX}.args')
    put('load_chunks',
        f'execute store result score #x {OBJ} run data get storage {TX}.args.x',
        f'execute store result score #z {OBJ} run data get storage {TX}.args.z')
    # The 3x3 area covers the corpse safety guard's short displacement too.
    for i, (dx, dz) in enumerate(( (x,z) for x in (-16,0,16) for z in (-16,0,16))):
        f['load_chunks'] += [
            offset('x', dx),
            offset('z', dz),
            f'execute store result storage {TX}.args.x{i} int 1 run scoreboard players get #x {OBJ}',
            f'execute store result storage {TX}.args.z{i} int 1 run scoreboard players get #z {OBJ}',
            offset('x', -dx),
            offset('z', -dz),
            score(f'added{i}', 0)]
    f['load_chunks'] += [f'{call("force_chunks")} with storage {TX}.args']
    f['force_chunks'] = [score('load_ok', 1)]
    f['verify_chunks'] = []
    f['cleanup'] = []
    for i in range(9):
        f['force_chunks'] += [
            f'$execute in $(dimension) store success score #forced{i} {OBJ} run forceload query $(x{i}) $(z{i})',
            f'$execute in $(dimension) unless score #forced{i} {OBJ} matches 1 store success score #added{i} {OBJ} run forceload add $(x{i}) $(z{i})',
            f'execute unless score #forced{i} {OBJ} matches 1 unless score #added{i} {OBJ} matches 1 run {score("load_ok", 0)}']
        f['verify_chunks'].append(f'$execute in $(dimension) unless loaded $(x{i}) 64 $(z{i}) run {score("load_ok", 0)}')
        f['cleanup'].append(f'$execute in $(dimension) if score #added{i} {OBJ} matches 1 run forceload remove $(x{i}) $(z{i})')
    put('dispatch',
        f'{call("verify_chunks")} with storage {TX}.args',
        f'$execute as {ALIVE} at @s if score #load_ok {OBJ} matches 1 run {call("collect")}',
        f'$execute as {ALIVE} unless score #load_ok {OBJ} matches 1 run {call("defer")}',
        f'{call("cleanup")} with storage {TX}.args',
        f'execute if score #busy {OBJ} matches 1 run {score("busy", 0)}')
    put('defer', f'scoreboard players set @s {WAIT} 1200', data('status', '"waiting-for-corpse-or-death-area"'))
    put('collect',
        score('busy', 2), data('status', '"snapshotting"'),
        score('corpses', 0), score('valid', 1), score('boxcount', 0),
        f'{call("collect_owned")} with storage {TX}.args',
        f'execute if score #corpses {OBJ} matches 0 run {call("defer")}',
        f'execute if score #corpses {OBJ} matches 0 run {score("busy", 1)}',
        f'execute if score #corpses {OBJ} matches 0 run return 0',
        f'execute store result score #stacks {OBJ} run data get storage {TX}.items',
        f'data modify storage {TX}.working set from storage {TX}.items',
        data('regular', '[]'),
        f'execute if data storage {TX}.working[0] run {call("partition")}',
        f'data modify storage {TX}.working set from storage {TX}.regular',
        f'execute if data storage {TX}.working[0] run {call("pack_box")}',
        f'data modify storage {TX}.boxes_working set from storage {TX}.boxes',
        f'execute if data storage {TX}.boxes_working[0] run {call("spawn_box")}',
        f'execute if score #valid {OBJ} matches 1 run {call("commit")} with storage {TX}.args',
        f'execute unless score #valid {OBJ} matches 1 run {call("fault")}',
        'return 1')
    put('collect_owned', f'$execute in $(dimension) as {OWNED} run {call("collect_one")}')
    put('collect_one',
        f'scoreboard players add #corpses {OBJ} 1',
        f'data modify storage {TX}.corpses append value {{}}',
        f'data modify storage {TX}.corpses[-1].UUID set from entity @s UUID',
        f'data modify storage {TX}.corpses[-1].Death set from entity @s Death',
        *(f'execute if data entity @s Death.{key}[0] run data modify storage {TX}.items append from entity @s Death.{key}[]' for key in LISTS))
    put('partition', score('shulker', 0),
        f'data modify storage {TX}.head set from storage {TX}.working[0]')
    for color in COLORS:
        f['partition'].append(f'execute if data storage {NS}:journal '+
            '{current:{head:{id:"minecraft:'+color+'shulker_box"}}} run '+score('shulker', 1))
    f['partition'] += [
        # Slot belongs to the source inventory, not the item component payload.
        f'execute if data storage {TX}.working[0].Slot run data remove storage {TX}.working[0].Slot',
        f'execute if score #shulker {OBJ} matches 1 run data modify storage {TX}.boxes append from storage {TX}.working[0]',
        f'execute if score #shulker {OBJ} matches 0 run data modify storage {TX}.regular append from storage {TX}.working[0]',
        f'data remove storage {TX}.working[0]',
        f'execute if data storage {TX}.working[0] run {call("partition")}']
    put('pack_box', data('current_box', '{id:"minecraft:shulker_box",count:1,components:{"minecraft:container":[],"minecraft:custom_data":{aethernum_recovery:1b}}}'))
    for n in range(27):
        p = f'execute if data storage {TX}.working[0] run '
        f['pack_box'] += [
            p+f'data modify storage {TX}.current_box.components."minecraft:container" append value {{slot:{n},item:{{id:"minecraft:stone",count:1}}}}',
            p+f'data modify storage {TX}.current_box.components."minecraft:container"[-1].item set from storage {TX}.working[0]',
            p+f'data remove storage {TX}.working[0]']
    f['pack_box'] += [
        f'data modify storage {TX}.boxes append from storage {TX}.current_box',
        f'execute if data storage {TX}.working[0] run {call("pack_box")}']
    put('spawn_box',
        # Item stays unpickable until every output Item has passed native readback.
        f'execute store success score #spawned {OBJ} run '+ 'summon minecraft:item ~ ~0.3 ~ {Item:{id:"minecraft:shulker_box",count:1},Tags:["aeth_recovery_hold","aeth_recovery_new"],PickupDelay:32767s,Age:-32768s,Invulnerable:1b,NoGravity:1b}',
        f'execute unless score #spawned {OBJ} matches 1 run {score("valid", 0)}',
        f'execute unless score #spawned {OBJ} matches 1 run return 0',
        f'data remove storage {TX}.check_box',
        f'data modify entity {CURRENT} Owner set from entity @s UUID',
        f'data modify entity {CURRENT} Item set from storage {TX}.boxes_working[0]',
        f'data modify storage {TX}.check_box set from entity {CURRENT} Item',
        score('changed', -1),
        f'execute store success score #changed {OBJ} run data modify storage {TX}.check_box set from storage {TX}.boxes_working[0]',
        f'execute unless score #changed {OBJ} matches 0 run {score("valid", 0)}',
        f'tag {CURRENT} remove aeth_recovery_new',
        f'scoreboard players add #boxcount {OBJ} 1',
        f'data remove storage {TX}.boxes_working[0]',
        f'execute if data storage {TX}.boxes_working[0] run {call("spawn_box")}')
    put('commit', data('status', '"clearing-sources"'), score('killed', 0),
        f'$execute in $(dimension) as {OWNED} run {call("empty_and_remove")}',
        f'execute unless score #killed {OBJ} = #corpses {OBJ} run {call("fault")}',
        f'execute if score #busy {OBJ} matches 2 run {call("deliver")}')
    put('empty_and_remove',
        # Corpse.remove() drops inventories even on /kill. Empty before killing.
        'data merge entity @s {Death:{MainInventory:[],ArmorInventory:[],OffHandInventory:[],Items:[]}}',
        score('ok', 0),
        f'execute store success score #ok {OBJ} '+ ' '.join(f'unless data entity @s Death.{key}[0]' for key in LISTS)+' run kill @s',
        f'scoreboard players operation #killed {OBJ} += #ok {OBJ}')
    put('deliver',
        data('status', '"delivering"'),
        f'execute as {HELD} run data merge entity @s {{PickupDelay:0s,Age:-32768s,NoGravity:0b}}',
        f'tag {HELD} remove aeth_recovery_hold',
        # A second death during the delay remains queued.
        f'scoreboard players operation @s {DEATHS} -= #observed {OBJ}',
        data('status', '"complete"'), score('busy', 0))
    put('fault', data('status', '"fault-review-journal-before-retry"'), score('busy', 3))
    return f


def build(destination):
    destination = Path(destination)
    # Refuse to alter a live or previously built pack by accident.
    destination.mkdir(parents=True, exist_ok=False)
    def write(path, value):
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value, encoding='utf-8')
    write('pack.mcmeta', json.dumps({'pack': {'pack_format': 48,
          'description': 'Opt-in Corpse items in shulkers after respawn (1.21.1)'}}, indent=2)+'\n')
    for tag in ('load', 'tick'):
        write(f'data/minecraft/tags/function/{tag}.json', json.dumps({'values': [f'{NS}:{tag}']})+'\n')
    for name, lines in functions().items():
        write(f'data/{NS}/function/{name}.mcfunction', '\n'.join(lines)+'\n')
    return destination


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path, help='new build directory, outside the live world')
    args = parser.parse_args()
    print(build(args.destination))
