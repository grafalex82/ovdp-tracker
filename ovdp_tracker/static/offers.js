"use strict";

const offerCurrencySelect = document.getElementById("currency");

// Show the selected currency from the saved snapshot as soon as the selection changes.
offerCurrencySelect.addEventListener("change", () => offerCurrencySelect.form.requestSubmit());
