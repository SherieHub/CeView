import { render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import CaptionOptionGrid from './CaptionOptionGrid';
import ValidateStage from './ValidateStage';
import { auditRecommendations } from './auditRecommendations';
import { figuresStillIn, flaggedFigures, UnsupportedFiguresNotice } from './unsupportedFigures';
import { buildContentResponse } from './testFixtures';
import { OverlayStackProvider } from '../../shared/useOverlayStack';
import type { CaptionMetadata, PlatformCaptions } from '../../../types';
import type { AuditState, PublishDraftState } from './contentStudioTypes';

const META: CaptionMetadata = {
  core_business_context: 'c',
  market_cultural_localization: 'l',
  psychological_elements: 'p',
  creative_tone_atmosphere: 't',
  algorithmic_platform_architecture: 'a',
};

describe('flaggedFigures / figuresStillIn', () => {
  it('splits the comma-separated metadata field and ignores blanks', () => {
    expect(flaggedFigures({ ...META, unsupported_numbers: '200, 5K, 30–50%' })).toEqual(['200', '5K', '30–50%']);
    expect(flaggedFigures({ ...META, unsupported_numbers: '' })).toEqual([]);
    expect(flaggedFigures(META)).toEqual([]);
    expect(flaggedFigures(undefined)).toEqual([]);
  });

  it('keeps only the figures an edited caption still contains, folding full-width digits', () => {
    expect(figuresStillIn(['200', '5K'], 'Only 200 bags left!')).toEqual(['200']);
    expect(figuresStillIn(['150'], '１５０ペソから')).toEqual(['150']);
    expect(figuresStillIn(['200'], 'Small-batch bags, while they last')).toEqual([]);
  });
});

describe('UnsupportedFiguresNotice', () => {
  it('renders nothing without figures', () => {
    const { container } = render(<UnsupportedFiguresNotice figures={[]} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('names the figures and asks the operator to confirm or remove them', () => {
    render(<UnsupportedFiguresNotice figures={['200', '5K']} />);
    const notice = screen.getByTestId('unsupported-figures');
    expect(notice).toHaveTextContent('Check these figures: 200, 5K.');
    expect(notice).toHaveTextContent('Confirm they’re true or remove them before publishing.');
  });

  it('uses singular wording for one figure, and a short label when compact', () => {
    const { rerender } = render(<UnsupportedFiguresNotice figures={['200']} />);
    expect(screen.getByTestId('unsupported-figures')).toHaveTextContent('Check this figure: 200.');
    rerender(<UnsupportedFiguresNotice figures={['200']} compact />);
    expect(screen.getByTestId('unsupported-figures')).toHaveTextContent('Not in your profile: 200');
  });
});

describe('caption option cards', () => {
  it('flag only the options whose captions state unsupported figures', () => {
    const captions: PlatformCaptions = {
      optionNames: ['A', 'B'],
      options: ['Only 200 bags left!', 'Fresh beans daily'],
      optionMetadata: [{ ...META, unsupported_numbers: '200' }, { ...META, unsupported_numbers: '' }],
      guide: [],
    };
    render(<CaptionOptionGrid captions={captions} selectedIndex={null} onSelect={vi.fn()} />);
    const [first, second] = screen.getAllByRole('article');
    expect(within(first).getByTestId('unsupported-figures')).toHaveTextContent('Not in your profile: 200');
    expect(within(second).queryByTestId('unsupported-figures')).toBeNull();
  });
});

describe('Validate stage', () => {
  const audit = { status: 'idle' } as unknown as AuditState;

  function renderValidate(caption: string, figures: string[]) {
    const draft = { caption } as unknown as PublishDraftState;
    return render(
      <OverlayStackProvider>
        <ValidateStage
          draft={draft}
          audit={audit}
          onAuditChange={vi.fn()}
          recommendations={null}
          onEditCaption={vi.fn()}
          onManageMedia={vi.fn()}
          unsupportedFigures={figures}
        />
      </OverlayStackProvider>,
    );
  }

  it('warns about flagged figures still in the caption about to be published', () => {
    renderValidate('Only 200 bags left! Join 5K+ fans.', ['200', '5K', '35']);
    expect(screen.getByTestId('unsupported-figures')).toHaveTextContent('Check these figures: 200, 5K.');
  });

  it('drops the warning once the operator has edited the figures out', () => {
    renderValidate('Small-batch bags, while they last.', ['200']);
    expect(screen.queryByTestId('unsupported-figures')).toBeNull();
  });
});

describe('compliance audit input', () => {
  it('does not send the figures check to the image audit', () => {
    const content = buildContentResponse();
    content.captions.instagram.optionMetadata = [{ ...META, unsupported_numbers: '200' }];
    const recs = auditRecommendations(content, 'instagram', 0);
    expect(recs).not.toHaveProperty('unsupported_numbers');
    expect(recs).toHaveProperty('core_business_context', 'c');
  });
});
