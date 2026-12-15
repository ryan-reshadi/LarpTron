import type { AnswerSource } from '../lib/orchestrator';

export function AnswerSources({ sources }: { sources?: AnswerSource[] }) {
  if (!sources?.length) return null;
  return (
    <span className="mt-1 block text-xs" aria-label="Sources">
      {sources.filter((source) => /^https?:\/\//i.test(source.url)).map((source) => (
        <a key={source.url} href={source.url} target="_blank" rel="noopener noreferrer"
          className="mr-2 underline">{source.title}</a>
      ))}
    </span>
  );
}
