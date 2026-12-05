const canvas = document.getElementById('gameCanvas');
const ctx = canvas.getContext('2d');

let hero = {
  x: 100,
  y: 200,
  size: 30,
  color: 'purple'
};

function drawHero() {
  ctx.fillStyle = hero.color;
  ctx.beginPath();
  ctx.arc(hero.x, hero.y, hero.size, 0, Math.PI * 2);
  ctx.fill();
}

function clearCanvas() {
  ctx.clearRect(0, 0, canvas.width, canvas.height);
}

function draw() {
  clearCanvas();
  drawHero();
}

draw();

document.getElementById('teleportButton').addEventListener('click', () => {
  hero.x = Math.random() * (canvas.width - hero.size * 2) + hero.size;
  hero.y = Math.random() * (canvas.height - hero.size * 2) + hero.size;
  draw();
});
