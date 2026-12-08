(() => {
  document.querySelectorAll('.like-form').forEach((form) => {
    const button = form.querySelector('.like-button');
    const heart = button.querySelector('.fa-heart');
    const label = button.querySelector('.like-label');

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (button.disabled) return;

      button.disabled = true;
      button.classList.add('is-pending');

      try {
        const response = await fetch(form.action, {
          method: 'POST',
          body: new FormData(form),
          credentials: 'same-origin',
          headers: { Accept: 'application/json' },
        });
        const result = await response.json();
        if (!response.ok || typeof result.liked !== 'boolean') {
          throw new Error('Could not update this like.');
        }

        button.classList.toggle('is-liked', result.liked);
        button.setAttribute('aria-pressed', String(result.liked));
        button.setAttribute('aria-label', `${result.liked ? 'Unlike' : 'Like'} this post`);
        label.textContent = result.liked ? 'Liked' : 'Like';
        heart.classList.toggle('fa-solid', result.liked);
        heart.classList.toggle('fa-regular', !result.liked);

        const post = form.closest('.post-card');
        const count = post.querySelector('[data-like-count]');
        const word = post.querySelector('[data-like-word]');
        count.textContent = String(result.like_count);
        word.textContent = result.like_count === 1 ? 'like' : 'likes';

        if (result.liked) {
          button.classList.remove('is-animating');
          void button.offsetWidth;
          button.classList.add('is-animating');
          window.setTimeout(() => button.classList.remove('is-animating'), 650);
        }
      } catch (_error) {
        window.location.reload();
      } finally {
        button.disabled = false;
        button.classList.remove('is-pending');
      }
    });
  });
})();
