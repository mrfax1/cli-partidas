# MineLAN Host

**Jogue Minecraft Java com outras pessoas sem abrir portas no roteador e sem instalar VPN.**

Este é o **cliente** do [MineLAN Hub](https://partidasagora.onrender.com/), o site onde a comunidade encontra partidas abertas de Minecraft Java. Você abre o seu mundo para LAN, roda o programa, e ele cuida do resto:

1. detecta que a sua partida LAN abriu;
2. cria um túnel temporário (via [Pinggy](https://pinggy.io)) para a sua partida ficar acessível pela internet;
3. publica a partida no site, com nome do mundo, versão, jogadores e o IP do túnel;
4. mantém tudo atualizado enquanto você joga;
5. quando você fecha o mundo, derruba o túnel e remove a partida da lista.

Quem quer jogar só entra no site, copia o IP da sala e cola em **Multijogador > Conexão Direta**.

---

## Download rápido (Windows)

**[Baixar minelan_host.exe (v1.0.0)](https://github.com/mrfax1/cli-partidas/releases/download/v1.0.0/minelan_host.exe)**

Todas as versões ficam na [página de releases](https://github.com/mrfax1/cli-partidas/releases).

### Como usar

1. Execute o `minelan_host.exe`.
2. Abra o **Minecraft Java** e entre no seu mundo.
3. Pressione `ESC` > **Abrir para LAN** > **Iniciar Mundo LAN**.
4. Pronto: em alguns segundos a sua partida aparece em <https://partidasagora.onrender.com/>.
5. Para encerrar, feche o mundo ou aperte `CTRL+C` na janela do programa. A partida some da lista sozinha.

> **Windows SmartScreen:** como o programa não tem assinatura digital paga, o Windows pode mostrar "O Windows protegeu o computador". Clique em **Mais informações > Executar assim mesmo**. Se quiser conferir antes de rodar, veja a seção de segurança logo abaixo.

---

## Tenho medo de malware. Posso confiar?

Desconfiar de um `.exe` baixado da internet é saudável. Por isso este projeto foi feito para ser **verificável por qualquer pessoa**:

- **O código-fonte é público.** Todo o programa é um único arquivo Python, o [`minelan_host.py`](minelan_host.py), que você pode ler inteiro aqui no GitHub. Ele usa só a biblioteca padrão do Python, sem dependências externas.
- **O executável foi compilado no próprio GitHub**, a partir do código-fonte público deste repositório. Ou seja, o que você baixa na página de releases vem do mesmo código que você pode ler, e não de um arquivo montado escondido no computador de alguém.
- **Você pode ignorar o `.exe` e rodar o código Python direto** (veja a próxima seção). Assim não precisa confiar em nenhum binário.

Nenhum método garante 100% de segurança sozinho, e por isso a melhor proteção é você poder conferir. Se você **não entende de programação**, tudo bem: dá para conferir mesmo assim.

### Peça para uma IA analisar o código

Abra o [`minelan_host.py`](minelan_host.py), copie todo o conteúdo e mande para uma IA de sua confiança (Claude, ChatGPT, Gemini etc.) com um pedido como este:

> Analise este script Python como um especialista em segurança. Ele contém malware, backdoor, keylogger, ladrão de senhas ou qualquer comportamento malicioso? Liste tudo o que ele faz na rede, no disco e no sistema, e diga se algo parece suspeito. Explique em linguagem simples.

### O que o programa faz (e não faz)

| O programa **faz** | O programa **não faz** |
|---|---|
| Escuta os anúncios de partida LAN do Minecraft **no seu próprio computador** | Não lê nem envia seus arquivos, senhas ou dados de contas |
| Pergunta ao seu Minecraft local o nome do mundo, a versão e quantos jogadores há | Não instala nada nem mexe no registro do Windows |
| Abre um túnel com o `ssh` do Windows até `free.pinggy.io` | Não executa código vindo da internet |
| Envia ao site `partidasagora.onrender.com` o nome do mundo, a versão, os jogadores e o endereço do túnel | Não fica rodando depois que você fecha o programa |
| Testa se há internet conectando em `1.1.1.1` e `8.8.8.8` | Não usa nenhuma biblioteca de terceiros |
| Cria uma pasta temporária com um mini-arquivo para o `ssh` aceitar a senha vazia do Pinggy, e apaga ao sair | |

Também ocupa localmente a porta `47653` (só para impedir que você abra duas cópias ao mesmo tempo).

---

## Rodar pelo código-fonte (sem compilar)

Você não precisa do `.exe`. Basta ter o Python e o cliente OpenSSH.

### Requisitos

- **Python 3.8 ou mais novo** (baixe em <https://www.python.org/downloads/>; no Windows, marque **Add Python to PATH** na instalação).
- **Cliente OpenSSH** (`ssh`). No Windows 10/11 costuma já vir instalado. Para conferir, abra o Prompt de Comando e rode:

  ```bat
  ssh -V
  ```

  Se der "comando não encontrado": **Configurações > Aplicativos > Recursos opcionais > Adicionar um recurso > Cliente OpenSSH**.

### Comandos

Com o Git:

```bash
git clone https://github.com/mrfax1/cli-partidas.git
cd cli-partidas
python minelan_host.py
```

Sem o Git, é só clicar em **Code > Download ZIP** neste repositório, extrair, abrir um terminal na pasta e rodar:

```bash
python minelan_host.py
```

No Linux e no macOS use `python3 minelan_host.py`. Não há nada para instalar com `pip`.

### Compilar o seu próprio `.exe` (opcional)

```bash
pip install pyinstaller
pyinstaller --onefile minelan_host.py
```

O executável aparece na pasta `dist/`.

---

## Como funciona por dentro

O programa funciona como uma máquina de estados:

| Estado | O que acontece |
|---|---|
| `WAITING_LAN` | Nenhuma partida aberta. Mostra as instruções e espera. |
| `DETECTING` | Partida encontrada; consulta nome, versão e jogadores. |
| `CREATING_TUNNEL` | Cria o túnel do Pinggy e testa se ele realmente funciona. |
| `ONLINE` | Partida e túnel ok. Heartbeat a cada 60 s para o site. |
| `RECONNECTING` | O túnel caiu ou a porta mudou. Recria e republica. |
| `STOPPING` | A partida fechou. Derruba o túnel e remove a partida do site. |

Ciclos: partida LAN a cada **3 s**, teste real do túnel a cada **10 s** e heartbeat a cada **60 s**. Se algo falha (internet, Pinggy ou site fora do ar), ele tenta de novo com intervalos progressivos de 2, 5, 10, 20 e 30 segundos.

---

## Avisos importantes

- **Qualquer pessoa pode entrar no seu mundo.** A partida fica pública na lista. Jogue em um mundo que você aceite compartilhar com desconhecidos, e faça backup de mundos importantes.
- **O túnel gratuito dura 60 minutos.** Depois disso o programa cria outro sozinho e atualiza o IP no site, mas quem está jogando precisa copiar o novo endereço e reconectar.
- **Só Minecraft Java Edition.**
- **Uma partida por conexão de internet**, e cada túnel só pode aparecer em uma partida.
- O site enxerga o IP público de quem publica a partida (é assim que ele identifica cada anfitrião) e o Pinggy intermedia o tráfego do túnel.

---

## Problemas comuns

| Problema | Solução |
|---|---|
| `O cliente OpenSSH (ssh) não foi encontrado` | Instale o Cliente OpenSSH (veja os requisitos acima). |
| `O MineLAN Host já está aberto em outra janela` | Feche a outra janela do programa e abra de novo. |
| A partida não aparece no site | Confirme que o mundo está aberto para LAN e que o programa mostra `ONLINE`. O site gratuito pode levar até ~1 min para "acordar". |
| `O site ainda tem este túnel registrado por outro IP` | Seu IP público mudou. Aguarde: o registro antigo expira sozinho em poucos minutos. |
| `O Pinggy parece estar offline` | O Pinggy é essencial para criar os túneis. O programa segue tentando; se persistir, tente mais tarde. |
| O antivírus apontou o `.exe` | Executáveis feitos com PyInstaller costumam gerar falsos positivos. Rode pelo código-fonte ou confira o código com uma IA, como explicado acima. |

---

## Links

- Site: <https://partidasagora.onrender.com/>
- Releases: <https://github.com/mrfax1/cli-partidas/releases>
- Código-fonte: [`minelan_host.py`](minelan_host.py)