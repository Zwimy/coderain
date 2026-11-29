/* Whether a turn is generating. App-wide on purpose: the Stop button, the aborter and the transcript belong to ONE view,
   but a run goes on when the reader leaves it, and the next view must know. */


export const gen = {
  busy: false,           // a turn is generating, somewhere
  slug: null,            // which story it is generating for
  onEnd: new Set(),      // views opened while it runs; each is told once when it ends, so it can repaint
};
