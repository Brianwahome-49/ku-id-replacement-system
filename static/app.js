// Small enhancements. The site works fully without JavaScript; this only adds polish.
(function () {
  "use strict";
  var reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // 1. Flash messages: close button, and success/info messages fade away after a while.
  function dismiss(el) {
    el.classList.add("leaving");
    setTimeout(function () { el.remove(); }, 350);
  }
  document.querySelectorAll(".flash").forEach(function (el) {
    var close = document.createElement("button");
    close.type = "button";
    close.className = "flash-close";
    close.setAttribute("aria-label", "Dismiss message");
    close.innerHTML = "&times;";
    close.addEventListener("click", function () { dismiss(el); });
    el.appendChild(close);

    // Errors and anything with a code in it stay until closed.
    var keep = el.classList.contains("error") || /\b\d{6}\b/.test(el.textContent);
    if (!keep) {
      var life = Math.min(12000, 4000 + el.textContent.length * 40);
      var timer = document.createElement("span");
      timer.className = "timer";
      timer.style.setProperty("--life", life + "ms");
      el.appendChild(timer);
      var t = setTimeout(function () { dismiss(el); }, life);
      el.addEventListener("mouseenter", function () { clearTimeout(t); timer.style.animationPlayState = "paused"; });
    }
  });

  // 2. Forms: show a spinner on the clicked button and stop double submissions
  //    (e.g. two applications or two payments from a double click).
  document.querySelectorAll("form").forEach(function (form) {
    form.addEventListener("submit", function (e) {
      if (form.dataset.sending) { e.preventDefault(); return; }
      if (form.method.toLowerCase() !== "post") return;
      form.dataset.sending = "1";
      var btn = e.submitter || form.querySelector("button[type=submit], button:not([type])");
      if (btn && !btn.classList.contains("link-button")) btn.classList.add("loading");
      // Allow another try if the page didn't change (e.g. the user pressed Back).
      setTimeout(function () { delete form.dataset.sending; if (btn) btn.classList.remove("loading"); }, 8000);
    });
  });

  // 3. Passport photo preview on the apply page.
  document.querySelectorAll("input[type=file][data-preview]").forEach(function (input) {
    var box = document.getElementById(input.dataset.preview);
    if (!box) return;
    input.addEventListener("change", function () {
      var file = input.files && input.files[0];
      if (!file || !/^image\//.test(file.type)) { box.classList.remove("show"); return; }
      var img = box.querySelector("img");
      img.src = URL.createObjectURL(file);
      box.querySelector("span").textContent = file.name + " · " + Math.round(file.size / 1024) + " KB";
      box.classList.remove("show"); void box.offsetWidth; box.classList.add("show");
    });
  });

  // 4. Count-up numbers on the staff dashboard.
  document.querySelectorAll("[data-count]").forEach(function (el) {
    var target = parseInt(el.dataset.count, 10) || 0;
    var prefix = el.dataset.prefix || "";
    var fmt = function (n) { return prefix + n.toLocaleString("en-KE"); };
    if (reduceMotion || target === 0) { el.textContent = fmt(target); return; }
    var start = null, duration = 900;
    function step(ts) {
      if (!start) start = ts;
      var p = Math.min(1, (ts - start) / duration);
      el.textContent = fmt(Math.round(target * (1 - Math.pow(1 - p, 3))));
      if (p < 1) requestAnimationFrame(step);
    }
    el.textContent = fmt(0);
    requestAnimationFrame(step);
  });

  // 5. Reveal home page sections as they scroll into view.
  var reveals = document.querySelectorAll(".reveal");
  if ("IntersectionObserver" in window && !reduceMotion) {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (en) {
        if (en.isIntersecting) { en.target.classList.add("visible"); io.unobserve(en.target); }
      });
    }, { threshold: 0.15 });
    reveals.forEach(function (el) { io.observe(el); });
  } else {
    reveals.forEach(function (el) { el.classList.add("visible"); });
  }

  // 6. Verification code box: keep digits only.
  document.querySelectorAll(".code-input").forEach(function (input) {
    input.addEventListener("input", function () { input.value = input.value.replace(/\D/g, "").slice(0, 6); });
  });

  // 7. Register page: show the university email made from the reg no (E35/1234/2022 -> 1234.2022@...).
  document.querySelectorAll("input[data-school-email]").forEach(function (input) {
    var out = document.getElementById(input.dataset.schoolEmail);
    if (!out) return;
    var example = out.textContent;
    function update() {
      var m = input.value.trim().toUpperCase().match(/^[A-Z][A-Z0-9]{1,4}\/(\d{3,6})\/(\d{4})$/);
      out.textContent = m ? m[1] + "." + m[2] + "@" + input.dataset.domain : example;
      out.classList.toggle("ok", !!m);
    }
    input.addEventListener("input", update);
    update();
  });
})();
