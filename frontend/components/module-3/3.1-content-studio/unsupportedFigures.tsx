/**
 * Figures a generated caption states that the business profile does not contain.
 *
 * The caption agent compares every number in a caption ("Only 200 bags", "5K+ fans",
 * "Open 5–10 PM") with the operator's own profile and returns the ones it cannot find
 * in `optionMetadata[i].unsupported_numbers`. Those are most likely invented, and a
 * caption is published under the operator's name, so they are shown as a warning for
 * the operator to confirm or remove. Nothing here edits the caption.
 */
import { AlertTriangle } from 'lucide-react';
import type { CaptionMetadata } from '../../../types';

export function flaggedFigures(metadata: CaptionMetadata | undefined): string[] {
  return (metadata?.unsupported_numbers ?? '')
    .split(',')
    .map((figure) => figure.trim())
    .filter(Boolean);
}

/**
 * The flagged figures the caption still contains. The operator may have edited the
 * caption since it was generated; a figure they removed or rewrote is no longer a concern.
 * NFKC folds full-width digits (Japanese captions) so "１５０" matches "150".
 */
export function figuresStillIn(figures: string[], caption: string): string[] {
  const text = caption.normalize('NFKC');
  return figures.filter((figure) => text.includes(figure.normalize('NFKC')));
}

interface UnsupportedFiguresNoticeProps {
  figures: string[];
  /** Smaller type and padding, for the option cards. */
  compact?: boolean;
}

export function UnsupportedFiguresNotice({ figures, compact }: UnsupportedFiguresNoticeProps) {
  if (figures.length === 0) return null;
  if (compact) {
    return (
      <div className="banner banner--warn banner--compact" data-testid="unsupported-figures">
        <AlertTriangle aria-hidden="true" />
        <span>
          <b>Not in your profile:</b> {figures.join(', ')}
        </span>
      </div>
    );
  }
  return (
    <div className="banner banner--warn" data-testid="unsupported-figures">
      <AlertTriangle aria-hidden="true" />
      <span>
        <b>Check {figures.length === 1 ? 'this figure' : 'these figures'}: {figures.join(', ')}.</b>{' '}
        {figures.length === 1 ? 'It isn’t' : 'They aren’t'} in your business profile, so the AI may have
        made {figures.length === 1 ? 'it' : 'them'} up. Confirm {figures.length === 1 ? 'it’s' : 'they’re'} true
        or remove {figures.length === 1 ? 'it' : 'them'} before publishing.
      </span>
    </div>
  );
}
