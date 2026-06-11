import copy
import math
import numpy as np
from torch.autograd import Variable
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.nn import init, Parameter

device = torch.device("cpu")

# Implementation of Deep Deterministic Policy Gradients (DDPG)
# Paper: https://arxiv.org/abs/1509.02971
# [Not the implementation used in the TD3 paper]
class NoisyLinear(nn.Linear):
    def __init__(self, in_features, out_features, sigma_init=0.05, bias=True, dtype=torch.float64):
        super(NoisyLinear, self).__init__(in_features, out_features, bias=True, dtype=dtype)  # TODO: Adapt for no bias
        # µ^w and µ^b reuse self.weight and self.bias
        self.sigma_init = sigma_init
        self.sigma_weight = Parameter(torch.Tensor(out_features, in_features))  # σ^w
        self.sigma_bias = Parameter(torch.Tensor(out_features))  # σ^b
        self.register_buffer('epsilon_weight', torch.zeros(out_features, in_features))
        self.register_buffer('epsilon_bias', torch.zeros(out_features))
        self.reset_parameters()

    def reset_parameters(self):
        if hasattr(self, 'sigma_weight'):  # Only init after all params added (otherwise super().__init__() fails)
            init.uniform_(self.weight, -math.sqrt(3 / self.in_features), math.sqrt(3 / self.in_features))
            init.uniform_(self.bias, -math.sqrt(3 / self.in_features), math.sqrt(3 / self.in_features))
            init.constant_(self.sigma_weight, self.sigma_init)
            init.constant_(self.sigma_bias, self.sigma_init)

    def forward(self, input):
        return F.linear(input, self.weight + self.sigma_weight * Variable(self.epsilon_weight).to(torch.device('cpu')),
                        self.bias + self.sigma_bias * Variable(self.epsilon_bias).to(torch.device('cpu')))
        # return F.linear(input, self.weight + self.sigma_weight * Variable(self.epsilon_weight).to(torch.device('cuda')),
        #                 self.bias + self.sigma_bias * Variable(self.epsilon_bias).to(torch.device('cuda')))


    def sample_noise(self):
        self.epsilon_weight = torch.randn(self.out_features, self.in_features)
        self.epsilon_bias = torch.randn(self.out_features)

    def remove_noise(self):
        self.epsilon_weight = torch.zeros(self.out_features, self.in_features)
        self.epsilon_bias = torch.zeros(self.out_features)


class Normalizer(object):

    def __init__(self, mean, variance):
        if isinstance(mean, list):
            mean = np.array(mean)
        if isinstance(variance, list):
            variance = np.array(variance)
        self.mean = mean
        # self.std = torch.tensor(np.sqrt(variance+0.00001)).to('cuda')
        self.std = torch.tensor(np.sqrt(variance + 0.00001)).to('cpu')

    def normalize(self, x):
        if isinstance(x, list):
            x = np.array(x)
        # print("x:{}\nmean:{}".format(x, self.mean))
        x = x - self.mean
        x = x / self.std

        return x
        # return Variable(torch.FloatTensor(x))

    def __call__(self, x, *args, **kwargs):
        return self.normalize(x)

class Actor(nn.Module):

    def __init__(self, n_states, n_actions, noisy=False):
        super(Actor, self).__init__()
        self.layers = nn.Sequential(
            nn.Linear(n_states, 128, dtype=torch.float64),
            nn.LeakyReLU(negative_slope=0.2),
            nn.Linear(128, 128, dtype=torch.float64),
            nn.Tanh(),
            nn.Dropout(0.3),
            nn.Linear(128, 64, dtype=torch.float64),
            nn.Tanh(),
        )
        if noisy:
            self.out = NoisyLinear(64, n_actions, dtype=torch.float64)
        else:
            self.out = nn.Linear(64, n_actions, dtype=torch.float64)
        self._init_weights()
        self.act = nn.Sigmoid()

    def _init_weights(self):

        for m in self.layers:
            if type(m) == nn.Linear:
                m.weight.data.normal_(0.0, 1e-2)
                m.bias.data.uniform_(-0.1, 0.1)

    def sample_noise(self):
        self.out.sample_noise()

    def forward(self, x):
        if not isinstance(x, torch.Tensor):
            x = torch.tensor(x, dtype=torch.float64)
        else:
            x = x.to(torch.float64)
        if x.requires_grad is False:
            x = x.clone().detach().requires_grad_(True)
        layers_out = self.layers(x)
        noisylayer_out = self.out(layers_out)
        out = self.act(noisylayer_out)
        res = out * 2 - 1
        return res


class Critic(nn.Module):

    def __init__(self, n_states, n_actions):
        super(Critic, self).__init__()
        self.state_input = nn.Linear(n_states, 128,dtype=torch.float64)
        self.action_input = nn.Linear(n_actions, 128,dtype=torch.float64)
        self.act = nn.Tanh()
        self.layers = nn.Sequential(
            nn.Linear(256, 256,dtype=torch.float64),
            nn.LeakyReLU(negative_slope=0.2),
            # nn.BatchNorm1d(256,dtype=torch.float64),

            nn.Linear(256, 64,dtype=torch.float64),
            nn.Tanh(),
            nn.Dropout(0.3),
            # nn.BatchNorm1d(64,dtype=torch.float64),
            nn.Linear(64, 1,dtype=torch.float64),
        )
        self._init_weights()

    def _init_weights(self):
        self.state_input.weight.data.normal_(0.0, 1e-2)
        self.state_input.bias.data.uniform_(-0.1, 0.1)

        self.action_input.weight.data.normal_(0.0, 1e-2)
        self.action_input.bias.data.uniform_(-0.1, 0.1)

        for m in self.layers:
            if type(m) == nn.Linear:
                m.weight.data.normal_(0.0, 1e-2)
                m.bias.data.uniform_(-0.1, 0.1)

    def forward(self, state, action):
        if not isinstance(state, torch.Tensor):
            state = torch.tensor(state, dtype=torch.float64)
        else:
            state = state.to(torch.float64)
        if state.requires_grad is False:
            state = state.clone().detach().requires_grad_(True)
        if not isinstance(action, torch.Tensor):
            action = torch.tensor(action, dtype=torch.float64)
        else:
            action = action.to(torch.float64)
        if action.requires_grad is False:
            action = action.clone().detach().requires_grad_(True)
        state = self.act(self.state_input(state))
        action = self.act(self.action_input(action))

        _input = torch.cat([state, action], dim=-1)
        value = self.layers(_input)
        return value


class DDPG(object):
    def __init__(self, state_dim, action_dim, discount=0.99, tau=0.000, init_lr=1e-3):
        self.actor = Actor(state_dim, action_dim).to(device)
        self.actor_target = copy.deepcopy(self.actor)
        self.actor_optimizer = torch.optim.Adam(self.actor.parameters(), lr=init_lr)

        self.critic = Critic(state_dim, action_dim).to(device)
        self.critic_target = copy.deepcopy(self.critic)
        self.critic_optimizer = torch.optim.Adam(self.critic.parameters(), weight_decay=1e-2)

        self.discount = discount
        self.tau = tau

    def select_action(self, state):
        if not isinstance(state, torch.Tensor):
            state = torch.tensor(state)
        state = torch.FloatTensor(state.reshape(1, -1)).to(device)
        return self.actor(state).cpu().data.numpy().flatten()


    def train(self, state, action, next_state, reward, not_done):
        # Compute the target Q value
        target_Q = self.critic_target(next_state, self.actor_target(next_state))
        target_Q = reward + (not_done * self.discount * target_Q).detach()

        # Get current Q estimate
        current_Q = self.critic(state, torch.tensor(action))

        # Compute critic loss
        critic_loss = F.mse_loss(current_Q, target_Q)

        # Optimize the critic
        self.critic_optimizer.zero_grad()
        critic_loss.backward()
        self.critic_optimizer.step()

        # Compute actor loss
        actor_loss = -self.critic(state, self.actor(state)).mean()

        # Optimize the actor 
        self.actor_optimizer.zero_grad()
        actor_loss.backward()
        self.actor_optimizer.step()

        # Update the frozen target models
        for param, target_param in zip(self.critic.parameters(), self.critic_target.parameters()):
            target_param.data.copy_(self.tau * param.data + (1 - self.tau) * target_param.data)

        for param, target_param in zip(self.actor.parameters(), self.actor_target.parameters()):
            target_param.data.copy_(self.tau * param.data + (1 - self.tau) * target_param.data)
            
        return actor_loss, critic_loss


    def save(self, filename):
        torch.save(self.critic.state_dict(), filename + "_critic")
        torch.save(self.critic_optimizer.state_dict(), filename + "_critic_optimizer")
        
        torch.save(self.actor.state_dict(), filename + "_actor")
        torch.save(self.actor_optimizer.state_dict(), filename + "_actor_optimizer")


    def load(self, filename):
        self.critic.load_state_dict(torch.load(filename + "_critic"))
        self.critic_optimizer.load_state_dict(torch.load(filename + "_critic_optimizer"))
        self.critic_target = copy.deepcopy(self.critic)

        self.actor.load_state_dict(torch.load(filename + "_actor"))
        self.actor_optimizer.load_state_dict(torch.load(filename + "_actor_optimizer"))
        self.actor_target = copy.deepcopy(self.actor)
        