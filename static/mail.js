function ownsMailPlayback(controller, epoch) {
  return (
    !controller.signal.aborted &&
    state.mailSpeechController === controller &&
    state.mailPlaybackEpoch === epoch
  );
}

function mailUrl(template, threadId) {
  return template.replace("THREAD_ID", encodeURIComponent(threadId));
}

const mailPrefetch = {
  conversations: new Map(),
  bodies: new Map(),
  generation: 0,
  maxAhead: 3,

  reset() {
    this.generation += 1;
    this.conversations.clear();
    this.bodies.clear();
  },

  conversation(threadId) {
    if (!this.conversations.has(threadId)) {
      this.conversations.set(threadId, fetch(
        mailUrl(window.VOICE_ENDPOINTS.mailConversation, threadId)
      ).then(async response => {
        const data = await response.json();
        if (!response.ok) {
          throw new Error(data.error || "Could not load conversation.");
        }
        return data;
      }));
    }

    return this.conversations.get(threadId);
  },

  body(threadId) {
    if (this.bodies.has(threadId)) return this.bodies.get(threadId);

    const entry = {
      chunks: [],
      complete: false,
	error: null,
	revision: 0,
      changed: null,

	wake() {
	    this.revision += 1;
	    const resolve = this.changed;
	    this.changed = null;
	    resolve?.();
	},
	
	waitForChange(revision) {
	    if (this.complete || this.error || this.revision !== revision) {
		return Promise.resolve();
	    }
	    
	    return new Promise(resolve => {
		this.changed = resolve;
		
		if (this.complete || this.error || this.revision !== revision) {
		    this.changed = null;
		    resolve();
		}
	    });
	}
    };

    entry.promise = fetch(
      mailUrl(window.VOICE_ENDPOINTS.mailSpeech, threadId)
    ).then(async response => {
      if (!response.ok || !response.body) {
        throw new Error(await response.text() || "Could not prepare email speech.");
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        const chunk = decoder.decode(value, { stream: true });
        if (chunk) {
          entry.chunks.push(chunk);
          entry.wake();
        }
      }

      const finalChunk = decoder.decode();
      if (finalChunk) {
        entry.chunks.push(finalChunk);
      }

      entry.complete = true;
      entry.wake();
    }).catch(error => {
      entry.error = error;
      entry.wake();
    });

    this.bodies.set(threadId, entry);
    return entry;
  },

  prefetch(queue) {
    for (const summary of queue.slice(0, this.maxAhead)) {
      this.conversation(summary.thread_id)
        .then(() => this.body(summary.thread_id))
        .catch(error => console.warn("Mail prefetch failed:", error));
    }
  },

  remove(threadId) {
    this.conversations.delete(threadId);
    this.bodies.delete(threadId);
  }
};

function spokenHeader(value) {
  return (value || "")
    // “Jane Doe <jane@example.com>” -> “Jane Doe”
    .replace(/\s*<[^>\r\n]*>/g, "")
    // A bare email address, if no display name was supplied.
    .replace(/\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b/g, "email address omitted")
    .replace(/\s+/g, " ")
    .trim();
}

function speechSafeText(value) {
  return (value || "")
    // Never allow angle-bracket mail addresses / markup into platform TTS.
    .replace(/<[^>\r\n]*>/g, "")
    // URLs are unpleasant and may make voices stop or ramble.
    .replace(/\bhttps?:\/\/[^\s<>"']+/gi, "link omitted")
    .replace(/\bwww\.[^\s<>"']+/gi, "link omitted")
    // Bare addresses are usually not useful to hear.
    .replace(/\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b/g, "email address omitted")
    // A few characters can produce unusually bad TTS behavior.
    .replace(/[<>[\]{}|\\^_`~]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

async function loadMailQueue() {
  setStatus("Loading inbox…");

  const response = await fetch(window.VOICE_ENDPOINTS.mailConversations);
  const data = await response.json();

  if (!response.ok) throw new Error(data.error || "Could not load inbox.");

  state.mailQueue = data.conversations || [];
    state.mailCurrent = null;
    mailPrefetch.prefetch(state.mailQueue);
}

async function playNextMail({ markCurrent = true } = {}) {
    stopMailPlayback();

    const controller = new AbortController();
    const { signal } = controller;
    const epoch = ++state.mailPlaybackEpoch;
    
    state.mailSpeechController = controller;
    
    let assistantMessage = null;
    let speaker = null;

    try {
        if (state.mailCurrent && markCurrent) {
            const readResponse = await fetch(
                mailUrl(
                    window.VOICE_ENDPOINTS.mailRead,
                    state.mailCurrent.thread_id
                ),
                { method: "POST", signal }
            );

	    if (!ownsMailPlayback(controller, epoch)) return;

            if (!readResponse.ok) {
                throw new Error("Could not mark the conversation as read.");
            }
        }

        if (!ownsMailPlayback(controller, epoch)) return;

	// Claim synchronously, before awaiting metadata. Thus another Play-next
	// invocation cannot select this same thread.
	const summary = state.mailQueue.shift();

	if (!summary) {
	    state.mailCurrent = null;
	    addMessage("assistant", "Your inbox queue is complete.");
	    speakText("Your inbox queue is complete.");
	    setStatus("Inbox complete.");
	    return;
	}

	mailPrefetch.prefetch(state.mailQueue);
	
	setStatus("Loading conversation…");
	
	const conversation = await mailPrefetch.conversation(summary.thread_id);
	
        if (!ownsMailPlayback(controller, epoch)) return;

	state.mailCurrent = {
	    ...conversation,
	    unread: summary.unread
	};
	
	const latest = state.mailCurrent.latest;

	const header = [
	    state.mailCurrent.unread
		? "Unread conversation."
		: "Red conversation.",
	    `${state.mailCurrent.message_count} message${
        state.mailCurrent.message_count === 1 ? "" : "s"
    }.`,
	    `From ${spokenHeader(latest.from) || "an unknown sender"}.`,
	    `Subject: ${speechSafeText(latest.subject) || "no subject"}.`,
	].join(" ");
	
	// Display and begin speaking the header before waiting for OpenAI.
	assistantMessage = addMessage("assistant", `${header} `, {
	    partial: true
	});
	
	speaker = createMailSpeaker(controller, epoch);

	// Deliberately do not await: playback should not wait on SQLite/Gmail.
	fetch(
	    mailUrl(window.VOICE_ENDPOINTS.mailReadAttempt, summary.thread_id),
	    { method: "POST" }
	).catch(error => console.warn("Could not record read attempt:", error));
	
	speaker.write(header + " ");

	setStatus("Preparing spoken email…");
	
	const body = mailPrefetch.body(summary.thread_id);
	let chunkIndex = 0;
	
	while (true) {
	    if (!ownsMailPlayback(controller, epoch)) return;
	    
	    while (chunkIndex < body.chunks.length) {
		const chunk = body.chunks[chunkIndex++];
		appendMessageText(assistantMessage, chunk);
		speaker.write(chunk);
	    }
	    
	    if (body.error) throw body.error;
	    if (body.complete) break;
	    
	    const revision = body.revision;
	    await body.waitForChange(revision);
	}
	
	mailPrefetch.prefetch(state.mailQueue);
	
	finalizeMessage(assistantMessage);
	speaker.finish();

	await speaker.done;

	if (!ownsMailPlayback(controller, epoch)) return;

	mailPrefetch.remove(summary.thread_id);

	setStatus("Ready.");

	if (!ownsMailPlayback(controller, epoch)) {
	    throw new DOMException("Playback stopped", "AbortError");
	}

	if (state.mailSpeechController === controller) {
	    setStatus("Ready.");
	}
	
    } catch (error) {
	if (state.mailSpeechController === controller) {
	    window.speechSynthesis?.cancel();
	}

        if (error.name === "AbortError") {
            if (assistantMessage) {
                appendMessageText(assistantMessage, "\n\n[Stopped]");
                finalizeMessage(assistantMessage);
            }
            setStatus("Stopped.");
            return;
        }

        console.error(error);
        setStatus(`Mail error: ${error.message}`);
    } finally {
        if (state.mailSpeechController === controller) {
            state.mailSpeechController = null;
        }
    }
}

async function archiveCurrentMail() {
  stopMailPlayback();

  if (!state.mailCurrent) {
    await playNextMail({ markCurrent: false });
    return;
  }

  const threadId = state.mailCurrent.thread_id;

  const response = await fetch(
    mailUrl(window.VOICE_ENDPOINTS.mailArchive, threadId),
    { method: "POST" }
  );

  if (!response.ok) {
    throw new Error(await response.text());
  }

  // Crucial: do not let a not-yet-claimed queue entry play after archive.
  state.mailQueue = state.mailQueue.filter(
    item => item.thread_id !== threadId
  );
  mailPrefetch.remove(threadId);
  state.mailCurrent = null;

  mailPrefetch.prefetch(state.mailQueue);

  speakText("Archived.");
  await playNextMail({ markCurrent: false });
}

async function saveMailDraft(text) {
    stopMailPlayback();

  const threadId = state.mailDraftThreadId;
  state.mailDraftThreadId = null;

  if (!threadId || !text?.trim()) {
    setStatus("No draft text received.");
    return;
  }

  const response = await fetch(
    mailUrl(window.VOICE_ENDPOINTS.mailDraft, threadId),
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text })
    }
  );

  if (!response.ok) throw new Error(await response.text());

  addMessage("assistant", "Draft saved. It has not been sent.");
  speakText("Draft saved. It has not been sent.");
  setStatus("Draft saved.");
}

if (window.VOICE_TASK === "mail") {
    function primeSpeech() {
	const synth = window.speechSynthesis;
	if (!synth) return;
	synth.resume();
    }

    el.mailNext?.addEventListener("click", () => {
	primeSpeech();
	playNextMail().catch(error => setStatus(`Mail error: ${error.message}`));
    });

    el.mailArchive?.addEventListener("click", () => {
	primeSpeech();
	archiveCurrentMail().catch(error => setStatus(`Mail error: ${error.message}`));
    });

  el.mailDraft?.addEventListener("click", () => {
    if (!state.mailCurrent) {
      speakText("There is no current conversation to reply to.");
      return;
    }

    state.mailDraftThreadId = state.mailCurrent.thread_id;
    el.speechPreview.textContent = "Dictate your draft reply, then release.";
    startEconomyRecording();
  });

    loadMailQueue()
	.then(() => {
	    setStatus("Inbox loaded. Press Play next to begin.");
	    addMessage("assistant", "Inbox loaded. Press Play next to begin.");
	})
	.catch(error => setStatus(`Mail error: ${error.message}`));
}

function stopMailPlayback() {
  // Invalidates all callbacks, fetch continuations, and delayed TTS work.
  state.mailPlaybackEpoch += 1;

  const controller = state.mailSpeechController;
  state.mailSpeechController = null;
  controller?.abort();

  state.mailSpeechUtterance = null;

  const synth = window.speechSynthesis;
  if (synth) {
    synth.cancel();

    // Do this directly rather than through an unowned timeout, which can
    // interfere with the next playback session on Safari.
    if (synth.paused) synth.resume();
  }
}

function createMailSpeaker(controller, epoch) {
  const signal = controller.signal;
  const synth = window.speechSynthesis;
  const queue = [];
  let buffer = "";
  let speaking = false;
  let finished = false;

  let resolveDone;
  const done = new Promise(resolve => {
    resolveDone = resolve;
  });

  function complete() {
    resolveDone();
  }

  signal.addEventListener("abort", complete, { once: true });

  function pump() {
    if (!ownsMailPlayback(controller, epoch) || speaking) return;

    if (!queue.length) {
      if (finished) {
        setStatus("Ready.");
        complete();
      }
      return;
    }

    if (!synth) {
      queue.length = 0;
      if (finished) complete();
      return;
    }

    const utterance = new SpeechSynthesisUtterance(queue.shift());
    utterance.voice = selectedSpeechVoice();
    utterance.rate = Number(el.speechRate.value);
    utterance.pitch = Number(el.speechPitch.value);

    speaking = true;
    state.mailSpeechUtterance = utterance;

    const advance = () => {
      if (!ownsMailPlayback(controller, epoch)) return;

      speaking = false;
      if (state.mailSpeechUtterance === utterance) {
        state.mailSpeechUtterance = null;
      }
      pump();
    };

    utterance.onstart = () => {
      if (ownsMailPlayback(controller, epoch)) {
        setStatus("Reading mail.");
      }
    };

    utterance.onend = advance;

    utterance.onerror = event => {
      console.warn("Mail TTS error:", event.error);
      advance();
    };

    setTimeout(() => {
      if (!ownsMailPlayback(controller, epoch)) return;

      try {
        synth.resume();
        synth.speak(utterance);
      } catch (error) {
        console.error("Mail TTS speak() failed:", error);
        speaking = false;
        advance();
      }
    }, 50);
  }

  function emit(text) {
    const cleaned = speechSafeText(text);
    if (cleaned) queue.push(cleaned);
  }

  function drain(flush = false) {
    while (buffer.length) {
      const sentence = buffer.slice(0, 260).match(/[.!?](?:\s+|$)/);

      let cut;
      if (sentence) {
        cut = sentence.index + sentence[0].length;
      } else if (buffer.length >= 260) {
        const space = buffer.lastIndexOf(" ", 260);
        cut = space >= 100 ? space : 260;
      } else if (flush) {
        cut = buffer.length;
      } else {
        break;
      }

      emit(buffer.slice(0, cut));
      buffer = buffer.slice(cut);
    }

    pump();
  }

  return {
    done,

    write(text) {
      if (!ownsMailPlayback(controller, epoch)) return;
      buffer += text;
      drain();
    },

    finish() {
      if (!ownsMailPlayback(controller, epoch)) return;
      finished = true;
      drain(true);
    }
  };
}

el.mailDraft?.addEventListener("pointerdown", event => {
  event.preventDefault();

  if (!state.mailCurrent) {
    speakText("There is no current conversation to reply to.");
    return;
  }

  stopMailPlayback();
  state.mailDraftThreadId = state.mailCurrent.thread_id;

  el.mailDraft.setPointerCapture?.(event.pointerId);
  startEconomyRecording(event.pointerId);
});

window.addEventListener("pointerup", event => {
  stopEconomyRecording(event.pointerId);
}, true);

window.addEventListener("pointercancel", event => {
  stopEconomyRecording(event.pointerId);
}, true);
