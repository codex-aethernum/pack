// New deaths only: an existing unmarked corpse is never migrated on load.
// Keep the same entity, death record, owner and inventory; never remove blocks.
(() => {
  const JoinLevel = Java.loadClass('net.neoforged.neoforge.event.entity.EntityJoinLevelEvent')
  const BlockPos = Java.loadClass('net.minecraft.core.BlockPos')
  const Direction = Java.loadClass('net.minecraft.core.Direction')
  const Axis = Java.loadClass('net.minecraft.core.Direction$Axis')
  const marker = 'codex_aethernum_gravel_guard_v1'

  function isGravel(state) {
    // KubeJS exposes the registry id directly. BlockState.is(Block) also has
    // Holder/TagKey overloads which Rhino cannot disambiguate from this block.
    return String(state.id) === 'minecraft:gravel'
  }

  function bounds(box) {
    // Use explicit Java methods. Never let a missing/non-numeric property turn
    // a safety loop into zero iterations through comparisons with NaN.
    const b = {minX: Number(box.min(Axis.X)), maxX: Number(box.max(Axis.X)),
      minY: Number(box.min(Axis.Y)), maxY: Number(box.max(Axis.Y)),
      minZ: Number(box.min(Axis.Z)), maxZ: Number(box.max(Axis.Z))}
    for (let value of [b.minX, b.maxX, b.minY, b.maxY, b.minZ, b.maxZ]) {
      if (!isFinite(value)) return null
    }
    if (b.maxX <= b.minX || b.maxY <= b.minY || b.maxZ <= b.minZ ||
        b.maxX - b.minX > 8 || b.maxY - b.minY > 20 || b.maxZ - b.minZ > 8) return null
    return b
  }

  function loadedBox(level, b) {
    if (!b || b.minY < level.getMinBuildHeight() || b.maxY >= level.getMaxBuildHeight()) return false
    const xs = [Math.floor(b.minX), Math.floor(b.maxX - 0.000001)]
    const zs = [Math.floor(b.minZ), Math.floor(b.maxZ - 0.000001)]
    for (let x of xs) for (let z of zs) {
      if (!level.hasChunkAt(new BlockPos(x, Math.floor(b.minY), z))) return false
    }
    return true
  }

  function safeMove(corpse, level, dx, dy, dz) {
    const x = corpse.getX() + dx, y = corpse.getY() + dy, z = corpse.getZ() + dz
    const floor = new BlockPos(Math.floor(x), Math.floor(y) - 1, Math.floor(z))
    const box = corpse.getBoundingBox().move(dx, dy, dz).expandTowards(0, 1.5, 0)
    if (!loadedBox(level, bounds(box)) || !level.hasChunkAt(floor)) return false
    if (!level.getBlockState(floor).isFaceSturdy(level, floor, Direction.UP)) return false
    if (level.containsAnyLiquid(box) || !level.noCollision(corpse, box)) return false
    // Check the whole swept body volume, not just its destination. Gravel may
    // be escaped, but stone walls/roofs and other obstacles must not be crossed.
    // The rectangular sweep is deliberately conservative for diagonal moves.
    const path = bounds(corpse.getBoundingBox().expandTowards(dx, dy, dz))
    if (!loadedBox(level, path)) return false
    for (let px = Math.floor(path.minX); px <= Math.floor(path.maxX - 0.000001); px++) {
      for (let py = Math.floor(path.minY); py <= Math.floor(path.maxY - 0.000001); py++) {
        for (let pz = Math.floor(path.minZ); pz <= Math.floor(path.maxZ - 0.000001); pz++) {
          // Pinned Rhino retains a loop-local const's first initialization.
          // Reassign with let so every visited coordinate is actually read.
          let state = level.getBlockState(new BlockPos(px, py, pz))
          if (!state.isAir() && !isGravel(state)) return false
        }
      }
    }
    corpse.teleportTo(x, y, z)
    return true
  }

  function uncover(corpse) {
    const level = corpse.level, origin = corpse.blockPosition()
    if (!level.hasChunkAt(origin) || !isGravel(level.getBlockState(origin))) return
    if (corpse.isPassenger() || corpse.isVehicle()) return
    // At most sixteen blocks up, through this gravel column only. A stone
    // ceiling stops the search; it never moves a body through a cave roof.
    for (let dy = 1; dy <= 16; dy++) {
      let position = origin.above(dy)
      if (!level.hasChunkAt(position)) break
      let state = level.getBlockState(position)
      if (isGravel(state)) continue
      if (state.isAir()) safeMove(corpse, level, 0, dy, 0)
      break
    }
    if (!isGravel(level.getBlockState(corpse.blockPosition()))) return
    // A low ceiling may leave a safe place beside the pile. Bounded search;
    // no world scan, chunk generation, terrain edits or inventory rewriting.
    for (let radius = 1; radius <= 2; radius++) {
      for (let dy = 0; dy <= 2; dy++) {
        for (let dx = -radius; dx <= radius; dx++) for (let dz = -radius; dz <= radius; dz++) {
          if (Math.max(Math.abs(dx), Math.abs(dz)) !== radius) continue
          if (safeMove(corpse, level, dx, dy, dz)) return
        }
      }
    }
  }

  NativeEvents.onEvent(JoinLevel, event => {
    const corpse = event.getEntity()
    if (event.getLevel().isClientSide() || String(corpse.getType()) !== 'corpse:corpse') return
    const data = corpse.getPersistentData()
    if (!event.loadedFromDisk()) data.putBoolean(marker, true)
    if (!data.getBoolean(marker)) return
    const server = corpse.getServer()
    function watch() {
      if (corpse.isRemoved()) return
      uncover(corpse)
      server.scheduleInTicks(20, watch)
    }
    server.scheduleInTicks(20, watch)
  })
})()
