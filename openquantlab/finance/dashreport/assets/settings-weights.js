(() => {
  const budget = 100;
  const clientside = window.dash_clientside = window.dash_clientside || {};

  function redistribute(peers, basis, remaining) {
    const total = peers.reduce((sum, index) => sum + basis[index], 0);
    const divisor = total || peers.length;
    const shares = peers.map(index => {
      const numerator = remaining * (total ? basis[index] : 1);
      return {
        index,
        units: Math.floor(numerator / divisor),
        remainder: numerator % divisor,
      };
    });
    const extra = remaining - shares.reduce((sum, share) => sum + share.units, 0);
    shares.sort((a, b) => b.remainder - a.remainder || a.index - b.index);
    for (let i = 0; i < extra; i += 1) {
      shares[i].units += 1;
    }
    return shares;
  }

  function sliderBounds(state, selected) {
    const peers = [];
    let available = budget;
    state.units.forEach((units, index) => {
      if (index !== selected) {
        if (state.pinned[index]) available -= units;
        else peers.push(index);
      }
    });
    const disabled = !peers.length || available === 0;
    return {peers, available, disabled, max: disabled ? 1 : available / budget};
  }

  function balance(...args) {
    const dash = window.dash_clientside;
    const size = (args.length - 2) / 2;
    const reset = args[2 * size];
    const previous = args[2 * size + 1];
    const trigger = dash.callback_context?.triggered_id;
    const noUpdate = dash.no_update;
    if (!previous || !trigger) {
      return Array(2 + 6 * size).fill(noUpdate);
    }

    function render(next, guidance = noUpdate) {
      const bounds = next.units.map((_, index) => sliderBounds(next, index));
      const oldBounds = previous.units.map((_, index) => sliderBounds(previous, index));
      if (guidance === "" && bounds.some(bound => bound.disabled)) {
        guidance = "Unpin another weight to adjust a locked slider.";
      }
      return [
        next === previous ? noUpdate : next,
        guidance,
        ...next.units.map((units, index) => {
          const value = units / budget;
          return args[index] === value ? noUpdate : value;
        }),
        ...next.pinned.map((value, index) => (
          value === previous.pinned[index] ? noUpdate : String(value)
        )),
        ...next.units.map((units, index) => (
          units === previous.units[index] ? noUpdate : String(units / budget)
        )),
        ...bounds.map((bound, index) => bound.max === oldBounds[index].max ? noUpdate : bound.max),
        ...bounds.map((bound, index) => bound.disabled === oldBounds[index].disabled ? noUpdate : bound.disabled),
        ...bounds.map((bound, index) => (
          bound.max === oldBounds[index].max ? noUpdate : {"--scoring-cap": String(bound.max)}
        )),
      ];
    }

    if (trigger === "scoring-reset") {
      const ticks = reset?.[previous.group];
      if (!ticks) return render(previous);
      return render({
        ...previous,
        units: ticks.slice(),
        pinned: Array(size).fill(false),
        active: null,
        basis: null,
      }, "");
    }

    const pin = previous.sliders.findIndex(id => trigger === `${id}_pin`);
    if (pin !== -1) {
      const pinned = previous.pinned.slice();
      pinned[pin] = !pinned[pin];
      return render({...previous, pinned, active: null, basis: null}, "");
    }

    const selected = previous.sliders.indexOf(trigger);
    if (selected === -1 || !Number.isFinite(args[selected])) return render(previous);
    const requested = Math.round(args[selected] * budget);
    if (requested === previous.units[selected]) return render(previous);
    const {peers, available, disabled} = sliderBounds(previous, selected);
    if (disabled) {
      return render(previous, "Unlock another weight before adjusting this one.");
    }

    const chosen = Math.min(available, Math.max(0, requested));
    const guidance = available < budget && requested >= available
      ? `Maximum ${available / budget} with the other weights kept fixed.`
      : "";
    if (chosen === previous.units[selected]) return render(previous, guidance);

    // Retain the ratios from the start of this edit. Rebalancing from
    // rounded intermediate values would drift when a handle moves back.
    const basis = previous.active === trigger ? previous.basis : previous.units;
    const units = previous.units.slice();
    units[selected] = chosen;
    for (const share of redistribute(peers, basis, available - chosen)) {
      units[share.index] = share.units;
    }
    const pinned = previous.pinned.slice();
    pinned[selected] = true;
    return render({...previous, units, pinned, active: trigger, basis}, guidance);
  }

  clientside.settingsWeights = {balance};
})();
