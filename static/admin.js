(() => {
  document.querySelectorAll('.member-delete-form').forEach((form) => {
    form.addEventListener('submit', (event) => {
      const { memberName, memberUsername } = form.dataset;
      const message = `Permanently delete ${memberName} (@${memberUsername})? This also removes their posts, comments, likes, follows, messages, and profile media.`;
      if (!window.confirm(message)) event.preventDefault();
    });
  });
})();
