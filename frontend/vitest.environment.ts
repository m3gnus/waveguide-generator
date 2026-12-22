import { createRequire } from 'node:module';
import { builtinEnvironments, type Environment } from 'vitest/runtime';
import { preloadJsdom } from './vitest.jsdom.ts';

/**
 * React's development build records a stack for every element it creates, to
 * list the parent components under its warnings. It stops by itself past 10,000
 * elements a second; the large editors spend a third of their test time on it,
 * so here it never starts. Rendering is the same, and so are the warnings apart
 * from that list.
 */
function skipElementStacks(): void {
  const internals = createRequire(import.meta.url)('react').__CLIENT_INTERNALS_DO_NOT_USE_OR_WARN_USERS_THEY_CANNOT_UPGRADE;
  if (internals && 'recentlyCreatedOwnerStacks' in internals) {
    Object.defineProperty(internals, 'recentlyCreatedOwnerStacks', { get: () => Infinity, set: () => {} });
  }
}

/** Vitest's own jsdom environment, started and run at less cost. */
export default {
  ...builtinEnvironments.jsdom,
  async setup(global, options) {
    preloadJsdom();
    const environment = await builtinEnvironments.jsdom.setup(global, options);
    skipElementStacks();
    return environment;
  },
} satisfies Environment;
