import { spacesPath } from '../library/api';
import type { SourceLine } from '../review/api';

export type QuestionSummary = { id: number; question: string; created_at?: string };
export type Citation = {
  id: number;
  document_id: number;
  filename: string;
  excerpt: string;
  page_no: number;
  bbox: SourceLine['bbox'] | null;
  preview_url: string | null;
  corrected?: boolean;
  replacement?: { id: number; value: string | number; excerpt?: string } | null;
};
export type Answer = QuestionSummary & { answer: string; citations: Citation[] };

export const questionsPath = (space: number) => `${spacesPath}/${space}/questions`;
