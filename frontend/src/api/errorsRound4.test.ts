import { expect, it } from 'vitest';
import cases from '../../../server/tests/fixtures/error_routes_round4.json';
import { refusalText } from './httpError';
import { solveFailureWords } from '../model/currentModel';

it.each(cases)('keeps the final text for $label', row => {
  const words = row.solve ? solveFailureWords(String(row.detail)) : refusalText(row.detail, row.label);
  expect(words).toBe(row.expected);
});
