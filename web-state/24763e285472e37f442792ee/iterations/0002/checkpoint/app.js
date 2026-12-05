const button = document.getElementById('testButton');
const output = document.getElementById('output');
button.addEventListener('click', () => {
  const currentTime = new Date().toLocaleTimeString();
  output.textContent = `Button clicked at: ${currentTime}`;
  console.log(`Button clicked at: ${currentTime}`);
});
