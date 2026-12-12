document.querySelectorAll('button[data-copy]').forEach((button) => {
  const code = document.getElementById(button.dataset.copy);
  const status = document.getElementById(button.getAttribute('aria-describedby'));
  let reset;
  button.hidden = false;
  button.addEventListener('click', async () => {
    clearTimeout(reset);
    status.textContent = '';
    try {
      await navigator.clipboard.writeText(code.textContent);
      status.textContent = 'Copied';
      reset = setTimeout(() => { status.textContent = ''; }, 2500);
    } catch {
      const panel = code.closest('details');
      if (panel) panel.open = true;
      const range = document.createRange();
      range.selectNodeContents(code);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      status.textContent = 'Select and copy the text manually.';
    }
  });
});
