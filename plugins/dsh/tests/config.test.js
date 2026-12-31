import test from 'node:test'
import assert from 'node:assert/strict'

import { Config } from '../index.js'

test('DSH config exposes hideSkillDock as a live boolean defaulting to false', () => {
  const defaults = Config({})
  assert.equal(typeof defaults.hideSkillDock.get, 'function')
  assert.equal(defaults.hideSkillDock.get(), false)
  assert.equal(Config({ hideSkillDock: true }).hideSkillDock.get(), true)
})
