# cc-plugin-h100i-led

Plugin de dispositivo para o [CoolerControl](https://gitlab.com/coolercontrol/coolercontrol) (5.x) que funciona como **driver completo** do **Corsair H100i** de primeira geração (fabricado pela CoolIT, USB `1b1c:0c04`, ID interno `0x3C`): **4 fans, bomba, temperatura do líquido e LED do bloco**.

O `liquidctl` identifica qualquer cooler `1b1c:0c04` como H110i GT, com 2 fans e uma bomba. No H100i isso dá errado: o canal que ele chama de "pump" é na verdade a 3ª fan, a 4ª fan e a bomba real ficam invisíveis, e o LED não tem controle. Este plugin conversa direto com o cooler e mostra os canais corretos.

## Recursos

- Dispositivo **Corsair H100i** com:
  - **fan1 e fan2** (Radiador 1 e 2) e **fan3 e fan4** (Topo 1 e 2): controle por porcentagem fixa. O CoolerControl aplica as curvas (perfis Graph, Mix etc.) e envia a porcentagem ao plugin.
  - **Bomba**: rotação real (índice 4 do cooler), só leitura.
  - **Líquido**: temperatura, para usar como fonte nos perfis.
  - **Curva gravada no cooler:** as fans declaram suporte a curva de hardware. Com a opção ativada no canal (o "AutoHWCurve" do CoolerControl), perfis que usam a temperatura do **líquido** são gravados no próprio H100i (5 pontos, com proteção de 60 °C = 100%) e continuam funcionando mesmo sem o CoolerControl. Perfis por CPU ou GPU continuam sendo calculados pelo CoolerControl.
- Canal de iluminação **LED do bloco**, no modo **Cor fixa**.
- **Brilho** de 10% a 100%. Aparece no seletor de "velocidade" da interface, porque é o único campo extra que a API de plugins oferece. O controlador não tem registrador de brilho, então o plugin escurece a cor antes de enviar.
- **Cor e brilho por Mode:** a configuração do LED fica gravada nos Modes do CoolerControl e é aplicada quando o modo é ativado.
- **Cores por temperatura da CPU:** modos listados em `temp_modes` no `config.json` mudam de cor conforme a temperatura do processador, com histerese para evitar troca constante. O padrão é o modo `CPU`: azul abaixo de 55 °C, amarelo até 75 °C e vermelho acima disso.
- **Reaplicação automática:** a cada 30 s o plugin lê a cor do LED e reaplica se ela tiver mudado, por exemplo depois de o PC voltar da suspensão.
- **Proteção:** se o CoolerControl parar, for reiniciado ou ficar 10 s sem responder (travado), as fans que estavam em porcentagem fixa (perfis por CPU ou GPU) recebem uma **curva de segurança** gravada no cooler, pela temperatura do líquido. O padrão é 25 °C → 30%, 30 °C → 40%, 35 °C → 60%, 40 °C → 85%, 45 °C → 100%, e pode ser alterado em `fallback_curve`. Quando o CoolerControl volta, ele retoma o controle.
- A cada 30 s o plugin também confere se as fans continuam em modo de porcentagem fixa e reaplica se o cooler tiver reiniciado.

## Requisitos

- Linux com CoolerControl 5.x e a integração com `liquidctl` ativa.
- Python 3.11 ou mais recente, com `python3-venv`.
- Pacote `liquidctl` do sistema (o plugin usa o acesso HID dele).

**Importante:** desative o dispositivo do `liquidctl` ("Corsair H110i GT") no CoolerControl, em **Settings → Devices**. O cooler guarda uma única "fan selecionada", então dois programas enviando comandos ao mesmo tempo podem aplicar uma configuração na fan errada. Antes de desativar, troque nos perfis as referências ao sensor de líquido antigo pelo sensor "Líquido" do plugin.

## Instalação

```sh
git clone https://github.com/marcosendler/cc-plugin-h100i-led.git
cd cc-plugin-h100i-led
sudo sh install.sh
```

O `install.sh` copia o plugin para `/var/lib/coolercontrol/plugins/h100i_led/`, cria um `venv` com `grpcio` e `protobuf` (com acesso aos pacotes do sistema) e reinicia o `coolercontrold`. O plugin roda como serviço `cc-plugin-h100i_led`, com privilégios de root para acessar o dispositivo USB.

## Uso

1. Em **Devices → H100i LED → LED do bloco**, escolha a cor e o brilho.
2. Para gravar no modo: ative o modo, ajuste o LED e use **salvar configurações atuais no modo**. Modos novos já gravam o LED.

### Configuração (`/var/lib/coolercontrol/plugins/h100i_led/config.json`)

| Chave | Descrição |
|---|---|
| `temp_modes` | Modos cuja cor segue a temperatura da CPU. Cada um tem `levels` (`from_c` e `color`) e `hysteresis_c`. |
| `mode_colors` | Cor reserva para modos salvos sem o LED. |
| `brightness` | Último brilho aplicado (0–100). |
| `fallback_curve` | Curva de segurança (pontos `[temperatura do líquido, %]`, até 5). |

Depois de editar o arquivo: `sudo systemctl restart cc-plugin-h100i_led`.

Logs: `journalctl -u cc-plugin-h100i_led`.

## Detalhes técnicos

- O protocolo é o CoolIT / Corsair Link: relatórios HID de 64 bytes no formato `[tamanho, (seq, opcode, registrador, dados…)…]`.
- Índices de fan (`FAN_Select 0x10`): 0 e 1 radiador, 2 e 3 conectores extras, 4 bomba. Porcentagem fixa: `FAN_Mode (0x12) = 0x02` e `FAN_FixedPWM (0x13) = 0–255`. Rotação: `0x16`. Temperatura do líquido: `0x0E` (byte alto + byte baixo/255).
- Cor fixa: `LED_SelectCurrent (0x04) = 0`, `LED_Mode (0x06) = 0x00` e `LED_CycleColors (0x0B) = 0x0C + RGB×4`. Leitura da cor atual em `0x07`.
- A interface com o CoolerControl usa gRPC sobre o socket Unix `/run/coolercontrol-plugin-h100i_led.sock`. O código em `gen/` é gerado a partir dos `.proto` oficiais em `proto/`.

Para regenerar o `gen/`:

```sh
python -m grpc_tools.protoc -Iproto --python_out=gen --grpc_python_out=gen $(cd proto && find . -name '*.proto')
```

## Licença

Copyright © 2026 Marcos Endler.

Este programa é software livre: você pode redistribuí-lo e/ou modificá-lo sob os termos da **GNU General Public License**, versão 3 ou (a seu critério) qualquer versão posterior, publicada pela Free Software Foundation. Veja o arquivo [LICENSE](LICENSE).

Os arquivos em `proto/` vêm do projeto [cc-plugins](https://gitlab.com/coolercontrol/cc-plugins) do CoolerControl, e o código em `gen/` é gerado a partir deles.

## Créditos

**Autor:** Marcos Endler. E-mail: marcos@endler.com.br. Site: [endler.com.br](https://endler.com.br).

Referências:

- [OpenCorsairLink](https://github.com/audiohacked/OpenCorsairLink) (GPL-2.0-or-later): documentação do protocolo de LED da CoolIT.
- [liquidctl](https://github.com/liquidctl/liquidctl): driver `coolit` e acesso HID.
- [CoolerControl](https://gitlab.com/coolercontrol/coolercontrol) e [cc-plugins](https://gitlab.com/coolercontrol/cc-plugins): API de plugins e arquivos `.proto`.

Este projeto não tem relação com a Corsair nem é endossado por ela. Use por sua conta e risco.
